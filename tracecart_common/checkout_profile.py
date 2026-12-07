"""Synthetic checkout inputs for the simulated store."""
import os
import sqlite3
from contextlib import closing
from pathlib import Path
from random import Random, SystemRandom

MOBILE_PREFIXES = (
    "139", "138", "136", "137", "135", "134", "159", "158", "152", "151", "150", "157",
    "188", "187", "147", "182", "183", "184", "178", "195", "198", "172", "197", "133",
    "153", "189", "180", "181", "177", "173", "199", "191", "193", "149", "190", "130",
    "131", "132", "156", "155", "186", "185", "176", "175", "166", "196",
)

_ADDRESS_DB = Path(__file__).resolve().parents[1] / ".checkout-addresses.sqlite3"


def _reserve_address(province: str, city: str, district: str, rng: Random) -> str:
    path = os.environ.get("TRACECART_CHECKOUT_ADDRESS_DB") or _ADDRESS_DB
    with closing(sqlite3.connect(path, timeout=15)) as db, db:
        db.execute("""CREATE TABLE IF NOT EXISTS checkout_addresses (
            province TEXT NOT NULL, city TEXT NOT NULL, district TEXT NOT NULL, detail TEXT NOT NULL,
            PRIMARY KEY (province, city, district, detail)
        ) WITHOUT ROWID""")
        for _ in range(100):
            stem = rng.choice(("霁禾坊", "栖雾巷", "泊云里", "榆沐街", "汀月弄", "竹屿路", "槐夕街", "芦星巷"))
            detail = rng.choice((
                f"{stem}{rng.randint(3, 268)}号{rng.randint(1, 17)}栋{rng.randint(101, 1899)}室",
                f"{stem}{rng.randint(2, 160)}号{rng.choice(('东', '西', '南', '北'))}门附近",
                f"{stem}{rng.randint(8, 198)}号{rng.choice(('乙', '甲', '附'))}{rng.randint(2, 29)}号",
            ))
            reserved = db.execute(
                "INSERT INTO checkout_addresses VALUES (?, ?, ?, ?) ON CONFLICT DO NOTHING",
                (province, city, district, detail),
            )
            if reserved.rowcount == 1:
                return detail
    raise RuntimeError("Could not reserve a unique synthetic checkout address")


def make_checkout_profile() -> dict[str, str]:
    rng = SystemRandom()
    province, city, districts = rng.choice((
        ("广东省", "广州市", ("天河区", "海珠区", "荔湾区")),
        ("广东省", "深圳市", ("福田区", "南山区", "宝安区")),
        ("浙江省", "杭州市", ("西湖区", "滨江区", "余杭区")),
        ("浙江省", "宁波市", ("海曙区", "江北区", "北仑区")),
        ("上海市", "上海市", ("徐汇区", "浦东新区", "静安区")),
        ("北京市", "北京市", ("朝阳区", "海淀区", "东城区")),
    ))
    suffix = rng.choice(("松果", "小满", "云朵", "青柚", "石榴", "川川", "星河", "麦芽", "阿沐"))
    recipient = rng.choice((suffix, rng.choice("林陈周许沈叶何江陶苏") + rng.choice("岚宁然宇禾悦辰乔可"),
                            rng.choice(("等风的", "晚睡的", "路过的", "慢半拍的")) + suffix))
    phone = f"{rng.choice(MOBILE_PREFIXES)}{rng.randrange(10**8):08d}"
    district = rng.choice(districts)
    detail = _reserve_address(province, city, district, rng)
    return dict(recipient=recipient, phone=phone, province=province, city=city, district=district, detail=detail)


def choose_payment() -> str:
    return SystemRandom().choice(("扫码支付", "跳转支付", "快捷卡支付"))
