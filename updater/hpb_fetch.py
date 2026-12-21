"""
ホットペッパービューティーの公開予約画面から空き状況を取得して availability.json を作る
--------------------------------------------------------------------------
・ログイン不要（お客様が見ている予約画面と同じ◎/×を読む）
・12時間ごとに GitHub Actions（または常時起動PC）で実行する想定
・1回の実行で「店舗ごとに クーポン1件＋スタッフ人数分」だけ読み込む軽い処理

仕組み:
  1. 店舗の「計測用クーポン」（一番短いカットなど）を選んだ状態にする
  2. スタッフ指名ごとの日時表（2週間分）を開き、◎の開始時刻を集める
  3. ◎の時刻 + クーポンの施術時間 = そのスタッフが空いている時間帯 とみなして合成
  4. ページ側で「メニュー所要時間が収まるか」を判定して○△×表示

使い方:
  python hpb_fetch.py                 # 取得して availability.json を書き出し
  python hpb_fetch.py --list          # 各店舗のスタッフIDとクーポン候補を表示（初期設定用）
  python hpb_fetch.py --out ../       # 書き出し先フォルダ指定
必要: pip install requests
"""
import argparse, json, re, sys, time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import requests

HERE = Path(__file__).resolve().parent
JST = timezone(timedelta(hours=9))
BASE = "https://beauty.hotpepper.jp"
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/131.0 Safari/537.36")
WAIT = 3  # 1リクエストごとの待ち時間（秒）。相手サイトに負荷をかけないため

RE_STYLIST = re.compile(r'reserve/schedule\?storeId=H\d+&(?:amp;)?stylistId=(T\d+)"[^>]*>(.*?)</a>', re.S)
RE_SLOT = re.compile(r'rsvRequestDate1=(\d{8})&(?:amp;)?rsvRequestTime1=(\d{4})')
RE_COUPON = re.compile(r'afterCoupon\?storeId=H\d+&(?:amp;)?couponId=(CP\d+)&(?:amp;)?addMenu=0')
RE_DUR = re.compile(r'施術時間合計（目安）：\s*(?:(\d+)時間)?\s*(?:(\d+)分)?')
RE_TAG = re.compile(r"<[^>]+>")


class HPB:
    def __init__(self):
        self.s = requests.Session()
        self.s.headers.update({"User-Agent": UA, "Accept-Language": "ja,en;q=0.8"})

    def get(self, path):
        time.sleep(WAIT)
        r = self.s.get(BASE + path, timeout=30)
        r.raise_for_status()
        return r.text

    def select_coupon(self, store_id, coupon_id):
        """クーポンを選んだ状態にして、そのページ（スタッフ一覧・施術時間入り）を返す"""
        return self.get(f"/CSP/bt/reserve/afterCoupon?storeId={store_id}&couponId={coupon_id}&addMenu=0&rootCd=10")

    def coupon_ids(self, store_id):
        html = self.get(f"/CSP/bt/reserve/?storeId={store_id}")
        return list(dict.fromkeys(RE_COUPON.findall(html)))

    def schedule(self, store_id, stylist_id):
        return self.get(f"/CSP/bt/reserve/schedule?storeId={store_id}&stylistId={stylist_id}")


def duration_min(html):
    m = RE_DUR.search(html)
    if not m or not (m.group(1) or m.group(2)):
        return None
    return int(m.group(1) or 0) * 60 + int(m.group(2) or 0)


def stylists(html):
    out = {}
    for sid, name in RE_STYLIST.findall(html):
        out[sid] = re.sub(r"\s+", " ", RE_TAG.sub("", name)).strip()
    return out


def pick_probe_coupon(hpb, store):
    """設定がなければ、先頭8件のクーポンから施術時間が一番短いものを自動で選ぶ"""
    if store.get("probe_coupon_id"):
        html = hpb.select_coupon(store["hpb_store_id"], store["probe_coupon_id"])
        return store["probe_coupon_id"], duration_min(html) or 60, html
    best = None
    for cid in hpb.coupon_ids(store["hpb_store_id"])[:8]:
        html = hpb.select_coupon(store["hpb_store_id"], cid)
        d = duration_min(html)
        if d and (best is None or d < best[1]):
            best = (cid, d, html)
    if not best:
        raise RuntimeError(f"{store['name']}: 計測用クーポンが見つかりません")
    # 最後に選んだクーポンをもう一度選び直してセッションを合わせる
    html = hpb.select_coupon(store["hpb_store_id"], best[0])
    return best[0], best[1], html


def to_hhmm(m):
    return f"{m // 60:02d}:{m % 60:02d}"


def free_from_starts(starts, probe_min, slot):
    """◎の開始時刻 → 空いている時間帯（区間リスト）"""
    span = -(-probe_min // slot) * slot
    cells = set()
    for t in starts:
        for x in range(t, t + span, slot):
            cells.add(x)
    out, cur = [], None
    for x in sorted(cells):
        if cur and x == cur[1]:
            cur[1] = x + slot
        else:
            if cur:
                out.append(cur)
            cur = [x, x + slot]
    if cur:
        out.append(cur)
    return [[to_hhmm(a), to_hhmm(b)] for a, b in out]


def build(cfg, list_only=False):
    hpb = HPB()
    now = datetime.now(JST)
    dates = [(now.date() + timedelta(days=i)) for i in range(cfg["days_ahead"])]
    slot = cfg["slot_minutes"]
    data = {"updated_at": now.isoformat(timespec="seconds"), "source": "HOT PEPPER Beauty",
            "slot_minutes": slot, "dates": [str(d) for d in dates], "menus": cfg["menus"], "stores": []}

    for store in cfg["stores"]:
        sid = store["hpb_store_id"]
        coupon, probe, html = pick_probe_coupon(hpb, store)
        found = stylists(html)
        print(f"[{store['name']}] 計測用クーポン {coupon}（{probe}分） スタッフ {len(found)}名")
        if list_only:
            for t, n in found.items():
                print(f"   {t}  {n}")
            continue

        alias = store.get("staff", {})
        s_out = {"id": store["id"], "name": store["name"],
                 "booking_url": f"{BASE}/CSP/bt/reserve/?storeId={sid}", "closed_dates": [], "staff": []}
        for t, hpb_name in found.items():
            a = alias.get(t, {})
            if a.get("hide"):
                continue
            starts = {}
            for d, hm in RE_SLOT.findall(hpb.schedule(sid, t)):
                starts.setdefault(f"{d[:4]}-{d[4:6]}-{d[6:]}", set()).add(int(hm[:2]) * 60 + int(hm[2:]))
            days = {str(d): {"off": False, "free": free_from_starts(starts.get(str(d), ()), probe, slot)}
                    for d in dates}
            s_out["staff"].append({
                "id": a.get("id", t), "hpb_stylist_id": t, "name": a.get("name", hpb_name),
                "role": a.get("role", ""),
                "booking_url": f"{BASE}/slnH{sid[1:]}/stylist/{t}/", "days": days})
            print(f"   {hpb_name} ({t}): ◎ {sum(len(v) for v in starts.values())}枠")
        data["stores"].append(s_out)
    return data


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--list", action="store_true")
    ap.add_argument("--out", default=str(HERE.parent))
    a = ap.parse_args()
    cfg = json.loads((HERE / "config.json").read_text(encoding="utf-8"))
    data = build(cfg, list_only=a.list)
    if a.list:
        return
    target = Path(a.out) / "availability.json"
    tmp = target.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
    tmp.replace(target)
    print("書き出し:", target)


if __name__ == "__main__":
    try:
        main()
    except Exception as e:
        # 失敗時は前回の availability.json がそのまま残る（ページは「最終更新」が古くなるだけ）
        print("エラー:", e, file=sys.stderr)
        sys.exit(1)
