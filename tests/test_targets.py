from outreach.targets import normalize_mobile, parse_tg_link, pick_target


def test_tg_links():
    assert parse_tg_link("https://t.me/demo_carwash_support") == ("username", "demo_carwash_support")
    assert parse_tg_link("https://t.me/+79990001122") == ("phone", "+79990001122")
    assert parse_tg_link("t.me/PSAservice/") == ("username", "psaservice")
    assert parse_tg_link("https://t.me/+AbCdEf123") is None          # приглашение в группу
    assert parse_tg_link("https://t.me/demo_shop_bot") is None            # бот
    assert parse_tg_link("https://t.me/joinchat/AAAA") is None
    assert parse_tg_link("https://t.me/s/somechannel") is None
    assert parse_tg_link("https://vk.com/club") is None
    assert parse_tg_link("") is None


def test_mobile():
    assert normalize_mobile("+7 (916) 000-77-17") == "+79160007717"
    assert normalize_mobile("8 916 000 77 17") == "+79160007717"
    assert normalize_mobile("9160007717") == "+79160007717"
    assert normalize_mobile("+7 (495) 123-45-67") is None            # городской
    assert normalize_mobile("") is None


def test_pick_target_order():
    c = {"socials": {"telegram": "https://t.me/owner_name"}, "phones": ["+7 916 000-77-17"]}
    assert pick_target(c) == ("username", "owner_name")
    c = {"socials": {}, "phones": ["+7 (495) 123-45-67", "8 916 000-77-17"]}
    assert pick_target(c) == ("phone", "+79160007717")
    c = {"socials": {"whatsapp": "https://wa.me/79161112233"}, "phones": ["+7 495 000-00-00"]}
    assert pick_target(c) == ("phone", "+79161112233")
    assert pick_target({"socials": {}, "phones": ["+7 495 000-00-00"]}) is None
