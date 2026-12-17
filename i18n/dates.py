"""언어별 "달·일"과 시각 표기 — "1월 13일" / "Jan 13" / "13. Jan.", "오후 2:10" / "2:10 PM" / "14:10".

⚠️ 앱 `local_date_text.dart`·`time_utils.dart`(formatTimeOfDay)와 **같은 표**다(CLDR 줄임 표기, `common_time_style`).
   푸시·메일과 앱 화면이 같은 날짜를 다르게 적지 않게 함께 고친다.
"""
from datetime import date, datetime

from i18n.messages import resolve_locale

_MONTHS = {
    "en": "Jan Feb Mar Apr May Jun Jul Aug Sep Oct Nov Dec",
    "de": "Jan. Feb. März Apr. Mai Juni Juli Aug. Sept. Okt. Nov. Dez.",
    "fr": "janv. févr. mars avr. mai juin juil. août sept. oct. nov. déc.",
    "es": "ene feb mar abr may jun jul ago sept oct nov dic",
    "it": "gen feb mar apr mag giu lug ago set ott nov dic",
    "nl": "jan feb mrt apr mei jun jul aug sep okt nov dec",
    "pt": "jan. fev. mar. abr. mai. jun. jul. ago. set. out. nov. dez.",
    "ru": "янв. февр. мар. апр. мая июн. июл. авг. сент. окт. нояб. дек.",
    "ar": "يناير فبراير مارس أبريل مايو يونيو يوليو أغسطس سبتمبر أكتوبر نوفمبر ديسمبر",
    "tr": "Oca Şub Mar Nis May Haz Tem Ağu Eyl Eki Kas Ara",
    "pl": "sty lut mar kwi maj cze lip sie wrz paź lis gru",
    "th": "ม.ค. ก.พ. มี.ค. เม.ย. พ.ค. มิ.ย. ก.ค. ส.ค. ก.ย. ต.ค. พ.ย. ธ.ค.",
    "sv": "jan. feb. mars apr. maj juni juli aug. sep. okt. nov. dec.",
    "hi": "जन॰ फ़र॰ मार्च अप्रैल मई जून जुल॰ अग॰ सित॰ अक्टू॰ नव॰ दिस॰",
    "id": "Jan Feb Mar Apr Mei Jun Jul Agu Sep Okt Nov Des",
}


def month_day(locale: str | None, day: date) -> str:
    lang = resolve_locale(locale).split("_")[0]
    m, d = day.month, day.day
    if lang == "ko":
        return f"{m}월 {d}일"
    if lang in ("ja", "zh"):
        return f"{m}月{d}日"
    if lang == "vi":
        return f"{d} thg {m}"
    name = _MONTHS[lang].split(" ")[m - 1]
    if lang == "en":
        return f"{name} {d}"
    if lang == "de":
        return f"{d}. {name}"
    if lang == "pt":
        return f"{d} de {name}"
    return f"{d} {name}"


# 12시간제로 적는 언어의 (오전, 오후). 나머지는 24시간제다.
_AM_PM_BEFORE = {"ko": ("오전", "오후"), "ja": ("午前", "午後"), "zh": ("上午", "下午")}
_AM_PM_AFTER = {"en": ("AM", "PM"), "hi": ("AM", "PM"), "ar": ("ص", "م")}


def month_day_time(locale: str | None, at: datetime) -> str:
    """"12월 19일 오후 2:10". at은 보여 줄 시간대로 바꿔서 넘긴다."""
    lang = resolve_locale(locale).split("_")[0]
    pm, h12 = at.hour >= 12, at.hour % 12 or 12
    if lang in _AM_PM_BEFORE:
        clock = f"{_AM_PM_BEFORE[lang][pm]} {h12}:{at.minute:02d}"
    elif lang in _AM_PM_AFTER:
        clock = f"{h12}:{at.minute:02d} {_AM_PM_AFTER[lang][pm]}"
    else:
        clock = f"{at.hour:02d}:{at.minute:02d}"
    return f"{month_day(locale, at.date())} {clock}"
