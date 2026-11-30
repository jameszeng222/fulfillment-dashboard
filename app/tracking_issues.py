"""Carrier address exception terminology used by the delivery warning rule."""

ADDRESS_TEXT = (
    r"\b(?:incorrect|insufficient|invalid|incomplete|wrong|missing|undeliverable)[ /-]+"
    r"(?:(?:delivery|shipping|street|destination) )?address\b"
    r"|\baddress (?:is |was )?(?:incorrect|insufficient|invalid|incomplete|wrong|not found|not recognized)\b"
    r"|\bno such (?:street|number|address)\b"
    r"|地址(?:错误|有误|不详|无效|不全|不完整|无法识别)"
)
ADDRESS_STATUS = r"(?:^|_)(?:invalid|incorrect|insufficient|incomplete|wrong)address$"


def address_issue_sql(substatus, description):
    return f"""(regexp_matches(lower(coalesce({substatus},'')), '{ADDRESS_STATUS}')
             OR regexp_matches(lower(coalesce({description},'')), '{ADDRESS_TEXT}'))"""
