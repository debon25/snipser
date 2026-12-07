import re

try:
    from rapidfuzz import process as fuzz_process, fuzz
    HAS_RAPIDFUZZ = True
except ImportError:
    HAS_RAPIDFUZZ = False


CONDITION_GRADE_LABELS = {
    "banned_or_parts": "брак / блокировка / не под выкуп",
    "defective": "есть заявленные дефекты / ремонт / слабый АКБ (требует осмотра)",
    "used_stated_ok": "дефекты не заявлены (требует осмотра)",
    "condition_unverified": "дефект в тексте не указан, состояние не раскрыто",
}

# ================= 1. ГОМОГЛИФЫ И ОЧИСТКА ТЕКСТА =================
_CYR_TO_LAT_HOMOGLYPHS = str.maketrans({
    "а": "a",
    "в": "b",
    "е": "e",
    "к": "k",
    "м": "m",
    "н": "h",
    "о": "o",
    "р": "p",
    "с": "c",
    "т": "t",
    "у": "y",
    "х": "x",
    "і": "i",
    "ї": "i",
    "ѕ": "s",
})

_KNOWN_HOMOGLYPH_WORDS = {
    "iphone", "ifon", "iphon", "ipone", "ipohne", "aifon",
    "apple", "icloud", "ios", "esim", "sim", "magsafe",
    "se", "xr", "xs", "pro", "max", "promax", "plus", "mini", "ultra",
    "samsung", "galaxy", "xiaomi", "redmi", "poco", "note", "pixel",
    "honor", "huawei", "realme", "vivo", "oppo", "watch",
    "gb", "tb",
}

_TOKEN_RE = re.compile(r"[a-zа-я0-9іїѕ]+")


def _normalize_homoglyph_tokens(text):
    def _repl(match):
        tok = match.group(0)
        has_lat = bool(re.search(r"[a-z]", tok))
        has_cyr = bool(re.search(r"[а-яіїѕ]", tok))
        if has_lat and has_cyr:
            # Не трогаем чисто русские единицы измерения вроде 128гб -> оставляем если хвост гб,
            # но для смешанных латинско-кириллических слов (іРhоnе, SЕ, хr, 16ProМах) приводим к латинице.
            if re.fullmatch(r"\d+(?:гб|тб|мп|вт|гц|мач|р|руб)", tok):
                return tok
            mapped = tok.translate(_CYR_TO_LAT_HOMOGLYPHS)
            if not re.search(r"[а-яіїѕ]", mapped):
                return mapped
        if has_cyr and not has_lat:
            mapped = tok.translate(_CYR_TO_LAT_HOMOGLYPHS)
            if mapped in _KNOWN_HOMOGLYPH_WORDS:
                return mapped
        return tok

    return _TOKEN_RE.sub(_repl, text)


def clean_text(text):
    if not text:
        return ""
    t = (
        str(text)
        .replace("\u00a0", " ")
        .replace("\u200b", "")
        .replace("\u200e", "")
        .replace("\u200f", "")
        .replace("\ufeff", "")
        .lower()
        .replace("ё", "е")
    )
    t = _normalize_homoglyph_tokens(t)

    # Частые опечатки брендов и модификаций
    t = re.sub(r"\b(?:ifon|iphon|ipone|ipohne|aifon|айфоша|айфоне|айфона|айфону)\b", "iphone", t)
    t = re.sub(r"(?:iphone|айфон)(\d)", r"iphone \1", t)
    t = re.sub(r"(?:iphone|айфон)(xr|хр|xs|хс|se|се)\b", r"iphone \1", t)
    t = re.sub(r"\b(pro|про)\s+(?:мах|тах)\b", r"\1 max", t)
    t = re.sub(r"\b(\d{2})(pro|про|mini|мини|plus|плюс|max|макс|promax|промакс)\b", r"\1 \2", t)
    t = re.sub(
        r"\b(xr|хр|xs|хс|pro|про|max|макс|promax|промакс|mini|мини|plus|плюс|ultra|ультра)(64|128|256|512|1024)\b",
        r"\1 \2",
        t,
    )
    t = re.sub(r"\b(se|се)(2020|2022)\b", r"\1 \2", t)
    t = re.sub(r"\b(акб|акк|акум|аккум|аккумулятор)(\d{2,3})\b", r"\1 \2", t)
    t = re.sub(r"\b(\d{2,3})(акб|акк|акум|аккум|аккумулятор)\b", r"\1 \2", t)

    t = re.sub(r"\b(?:sumsung|samsyng|самс)\b", "samsung", t)
    t = re.sub(r"\b(?:ксиоми|ксяоми|сяоми|ксиаоми)\b", "xiaomi", t)
    return t


# ================= 2. ОТРЕЗАНИЕ SEO-ПРОСТЫНЕЙ И ВТОРИЧНЫХ УСТРОЙСТВ =================
_SEO_HEADER_RE = re.compile(
    r"(?:^|\n)\s*(?:#\s*поисков\w*|похожие\s+запросы|поисковые\s+запросы|теги\s+для\s+поиска|"
    r"для\s+поиска\s*:|теги\s*:|ключевые\s+слова|tags\s*:)",
    re.IGNORECASE,
)

_DOT_SPACER_RE = re.compile(r"(?:\n\s*[.\-_•*]{1,3}\s*){4,}\n")

_BRAND_OR_SERIES_TOKEN_RE = re.compile(
    r"\b(?:iphone|айфон|samsung|самсунг|galaxy|xiaomi|redmi|редми|poco|поко|"
    r"honor|хонор|huawei|хуавей|realme|реалми|vivo|oppo|pixel|пиксель|oneplus|"
    r"infinix|tecno|motorola|nokia|s2[0-5]|a[1-7]\d|note\s*\d{1,2}|mate\s*\d{1,2})\b"
)

_NORMAL_SENTENCE_VERB_RE = re.compile(
    r"\b(?:продам|продаю|продается|состояние|работает|работают|комплект|покупал\w*|"
    r"носил\w*|пользовал\w*|менял\w*|ремонт\w*|аккумулятор|батаре\w*|экран)\b"
)


def strip_seo_spam(text):
    if not text:
        return ""
    raw = str(text)

    # 1. Явные заголовки SEO-блоков («Похожие запросы», «#Поисковые», «Теги для поиска»)
    m_hdr = _SEO_HEADER_RE.search(raw)
    if m_hdr:
        raw = raw[:m_hdr.start()]

    # 2. Разделители из столбика точек (. \n . \n . \n .), если хвост похож на облако моделей
    m_dots = _DOT_SPACER_RE.search(raw)
    if m_dots:
        tail = clean_text(raw[m_dots.end():])
        if len(_BRAND_OR_SERIES_TOKEN_RE.findall(tail)) >= 3:
            raw = raw[:m_dots.start()]

    # 3. Построчная фильтрация явных SEO-перечислений моделей
    kept_lines = []
    seo_tail_started = False
    for line in raw.splitlines():
        cl = clean_text(line).strip()
        if not cl:
            if not seo_tail_started:
                kept_lines.append(line)
            continue

        brand_hits = len(_BRAND_OR_SERIES_TOKEN_RE.findall(cl))
        slash_count = cl.count("/") + cl.count("|")
        num_tokens = len(re.findall(r"\b\d{1,2}(?:[a-zа-я+]{0,3})\b", cl))
        has_sentence_words = bool(_NORMAL_SENTENCE_VERB_RE.search(cl))

        is_seo_line = (
            (brand_hits >= 4 and not has_sentence_words)
            or (brand_hits >= 2 and slash_count >= 4 and not has_sentence_words)
            or (slash_count >= 6 and num_tokens >= 6 and not has_sentence_words)
            or (num_tokens >= 10 and brand_hits >= 1 and not has_sentence_words)
        )
        if is_seo_line:
            seo_tail_started = True
            continue
        if seo_tail_started and not has_sentence_words and (brand_hits >= 1 or num_tokens >= 4):
            continue
        seo_tail_started = False
        kept_lines.append(line)

    return "\n".join(kept_lines)


# ================= 3. БЕЛЫЙ СПИСОК МОДЕЛЕЙ =================
SEP = r"[\s\-_.]*"
PAREN_SEP = r"[\s\-_.()]*"
TIGHT_SEP = r"[\-_.]*"
PLUS_MOD = r"(?:\+(?!\w)|(?:plus|плюс)\b)"
NO_UNIT_AFTER = r"(?!\.\d)(?!\s*(?:дн|дня|дней|мес|лет|год|р\b|руб|byn|%|шт|гб|gb|мп|mp|вт|w\b|мкр|дом|кв|этаж\w*))"
MULTI_SUFFIX = r"(?:\+(?!\w)|(?:pro|про|max|макс|mini|мини|plus|плюс|ultra|ультра|fe|фе|lite|лайт|xl|хл)\b)"
SINGLE_SUFFIX = r"(?:t|т|e|е|a|а|s|с)\b"
NO_SUFFIX = rf"(?!{SEP}{MULTI_SUFFIX})(?!{TIGHT_SEP}{SINGLE_SUFFIX}){NO_UNIT_AFTER}"

BRIDGE_STOP = r"(?:iphone|айфон|айф|apple|эпл|ios|айос|pro|про|max|макс|mini|мини|plus|плюс|xs|хс|xr|хр|se|се|x|х|гб|gb|watch|вотч|часы)"
IPHONE_BRIDGE = rf"(?:{SEP}|\s+(?:(?!{BRIDGE_STOP}\b)[а-яa-z]+\s+){{0,2}})(?<!ios\s)(?<!айос\s)(?<!watch\s)(?<!вотч\s)"

MODELS_WHITELIST = [
    # --- APPLE iPHONE (от XR / SE 2020 до 16 Pro Max + 16e) ---
    ("iPhone 16 Pro Max", "apple", rf"\b16{SEP}(?:pro{SEP}max|про{SEP}макс|промакс|promax)\b", [256, 512, 1024], "iPhone 16 Pro Max"),
    ("iPhone 16 Pro", "apple", rf"\b16{SEP}(?:pro|про)\b(?!{SEP}(?:max|макс))", [128, 256, 512, 1024], "iPhone 16 Pro"),
    ("iPhone 16 Plus", "apple", rf"\b16{SEP}{PLUS_MOD}", [128, 256, 512], "iPhone 16 Plus"),
    ("iPhone 16e", "apple", rf"\b16{TIGHT_SEP}(?:e|е)\b(?!\.)", [128, 256, 512], "iPhone 16e"),
    ("iPhone 16", "apple", rf"(?:(?:iphone|айфон|айф|apple|эпл){IPHONE_BRIDGE}16\b|\b16{SEP}(?:айфон|iphone)\b){NO_SUFFIX}", [128, 256, 512], "iPhone 16"),

    ("iPhone 15 Pro Max", "apple", rf"\b15{SEP}(?:pro{SEP}max|про{SEP}макс|промакс|promax)\b", [256, 512, 1024], "iPhone 15 Pro Max"),
    ("iPhone 15 Pro", "apple", rf"\b15{SEP}(?:pro|про)\b(?!{SEP}(?:max|макс))", [128, 256, 512, 1024], "iPhone 15 Pro"),
    ("iPhone 15 Plus", "apple", rf"\b15{SEP}{PLUS_MOD}", [128, 256, 512], "iPhone 15 Plus"),
    ("iPhone 15", "apple", rf"(?:(?:iphone|айфон|айф|apple|эпл){IPHONE_BRIDGE}15\b|\b15{SEP}(?:айфон|iphone)\b){NO_SUFFIX}", [128, 256, 512], "iPhone 15"),

    ("iPhone 14 Pro Max", "apple", rf"\b14{SEP}(?:pro{SEP}max|про{SEP}макс|промакс|promax)\b", [128, 256, 512, 1024], "iPhone 14 Pro Max"),
    ("iPhone 14 Pro", "apple", rf"\b14{SEP}(?:pro|про)\b(?!{SEP}(?:max|макс))", [128, 256, 512, 1024], "iPhone 14 Pro"),
    ("iPhone 14 Plus", "apple", rf"\b14{SEP}{PLUS_MOD}", [128, 256, 512], "iPhone 14 Plus"),
    ("iPhone 14", "apple", rf"(?:(?:iphone|айфон|айф|apple|эпл){IPHONE_BRIDGE}14\b|\b14{SEP}(?:айфон|iphone)\b){NO_SUFFIX}", [128, 256, 512], "iPhone 14"),

    ("iPhone 13 Pro Max", "apple", rf"\b13{SEP}(?:pro{SEP}max|про{SEP}макс|промакс|promax)\b", [128, 256, 512, 1024], "iPhone 13 Pro Max"),
    ("iPhone 13 Pro", "apple", rf"\b13{SEP}(?:pro|про)\b(?!{SEP}(?:max|макс))", [128, 256, 512, 1024], "iPhone 13 Pro"),
    ("iPhone 13 mini", "apple", rf"\b13{SEP}(?:mini|мини)\b", [128, 256, 512], "iPhone 13 mini"),
    ("iPhone 13", "apple", rf"(?:(?:iphone|айфон|айф|apple|эпл){IPHONE_BRIDGE}13\b|\b13{SEP}(?:айфон|iphone)\b|\bтринадцатый\s*айфон\b){NO_SUFFIX}", [128, 256, 512], "iPhone 13"),

    ("iPhone 12 Pro Max", "apple", rf"\b12{SEP}(?:pro{SEP}max|про{SEP}макс|промакс|promax)\b", [128, 256, 512], "iPhone 12 Pro Max"),
    ("iPhone 12 Pro", "apple", rf"\b12{SEP}(?:pro|про)\b(?!{SEP}(?:max|макс))", [128, 256, 512], "iPhone 12 Pro"),
    ("iPhone 12 mini", "apple", rf"\b12{SEP}(?:mini|мини)\b", [64, 128, 256], "iPhone 12 mini"),
    ("iPhone 12", "apple", rf"(?:(?:iphone|айфон|айф|apple|эпл){IPHONE_BRIDGE}12\b|\b12{SEP}(?:айфон|iphone)\b|\bдвенадцатый\s*айфон\b){NO_SUFFIX}", [64, 128, 256], "iPhone 12"),

    ("iPhone 11 Pro Max", "apple", rf"\b11{SEP}(?:pro{SEP}max|про{SEP}макс|промакс|promax)\b", [64, 256, 512], "iPhone 11 Pro Max"),
    ("iPhone 11 Pro", "apple", rf"\b11{SEP}(?:pro|про)\b(?!{SEP}(?:max|макс))", [64, 256, 512], "iPhone 11 Pro"),
    ("iPhone 11", "apple", rf"(?:(?:iphone|айфон|айф|apple|эпл){IPHONE_BRIDGE}11\b|\b11{SEP}(?:айфон|iphone)\b|\bодиннадцатый\s*айфон\b){NO_SUFFIX}", [64, 128, 256], "iPhone 11"),

    ("iPhone XS Max", "apple", rf"\b(?:xs|хс|икс{SEP}эс){SEP}(?:max|макс)\b", [64, 256, 512], "iPhone XS Max"),
    ("iPhone XS", "apple", rf"\b(?:xs|хс|икс{SEP}эс)\b(?!{SEP}(?:max|макс))", [64, 256, 512], "iPhone XS"),
    ("iPhone XR", "apple", rf"\b(?:xr|хр|икс{SEP}эр|хr)\b", [64, 128, 256], "iPhone XR"),
    ("iPhone SE 2022", "apple", rf"(?<!watch\s)(?<!вотч\s)\b(?:se|се){PAREN_SEP}(?:2022|3|22)\b", [64, 128, 256], "iPhone SE 2022"),
    ("iPhone SE 2020", "apple", rf"(?<!watch\s)(?<!вотч\s)\b(?:se|се){PAREN_SEP}(?:2020|2|20)\b", [64, 128, 256], "iPhone SE 2020"),

    # --- SAMSUNG (актуальные S22–S25 и A54–A56) ---
    ("Samsung S25 Ultra", "android", rf"\bs{SEP}25{SEP}(?:ultra|ультра)\b", [256, 512, 1024], "Samsung S25 Ultra"),
    ("Samsung S25 Plus", "android", rf"\bs{SEP}25{SEP}{PLUS_MOD}", [256, 512], "Samsung S25 Plus"),
    ("Samsung S25", "android", rf"\b(?:samsung|самсунг|galaxy)?{SEP}s{TIGHT_SEP}25\b{NO_SUFFIX}", [128, 256, 512], "Samsung S25"),

    ("Samsung S24 Ultra", "android", rf"\bs{SEP}24{SEP}(?:ultra|ультра)\b", [256, 512, 1024], "Samsung S24 Ultra"),
    ("Samsung S24 Plus", "android", rf"\bs{SEP}24{SEP}{PLUS_MOD}", [256, 512], "Samsung S24 Plus"),
    ("Samsung S24 FE", "android", rf"\bs{SEP}24{SEP}(?:fe|фе)\b", [128, 256, 512], "Samsung S24 FE"),
    ("Samsung S24", "android", rf"\b(?:samsung|самсунг|galaxy)?{SEP}s{TIGHT_SEP}24\b{NO_SUFFIX}", [128, 256], "Samsung S24"),

    ("Samsung S23 Ultra", "android", rf"\bs{SEP}23{SEP}(?:ultra|ультра)\b", [256, 512, 1024], "Samsung S23 Ultra"),
    ("Samsung S23 Plus", "android", rf"\bs{SEP}23{SEP}{PLUS_MOD}", [256, 512], "Samsung S23 Plus"),
    ("Samsung S23 FE", "android", rf"\bs{SEP}23{SEP}(?:fe|фе)\b", [128, 256], "Samsung S23 FE"),
    ("Samsung S23", "android", rf"\b(?:samsung|самсунг|galaxy)?{SEP}s{TIGHT_SEP}23\b{NO_SUFFIX}", [128, 256], "Samsung S23"),

    ("Samsung S22 Ultra", "android", rf"\bs{SEP}22{SEP}(?:ultra|ультра)\b", [128, 256, 512], "Samsung S22 Ultra"),
    ("Samsung S22 Plus", "android", rf"\bs{SEP}22{SEP}{PLUS_MOD}", [128, 256], "Samsung S22 Plus"),
    ("Samsung S22", "android", rf"\b(?:samsung|самсунг|galaxy)?{SEP}s{TIGHT_SEP}22\b{NO_SUFFIX}", [128, 256], "Samsung S22"),

    ("Samsung A56", "android", rf"\b(?:samsung|самсунг|galaxy)?{SEP}(?:a|а){TIGHT_SEP}56\b{NO_UNIT_AFTER}", [128, 256], "Samsung A56"),
    ("Samsung A55", "android", rf"\b(?:samsung|самсунг|galaxy)?{SEP}(?:a|а){TIGHT_SEP}55\b{NO_UNIT_AFTER}", [128, 256], "Samsung A55"),
    ("Samsung A54", "android", rf"\b(?:samsung|самсунг|galaxy)?{SEP}(?:a|а){TIGHT_SEP}54\b{NO_UNIT_AFTER}", [128, 256], "Samsung A54"),

    # --- XIAOMI / REDMI / POCO ---
    ("Redmi Note 14 Pro Plus", "android", rf"\b(?:redmi|редми)?{SEP}(?:note|ноут|нот){SEP}14{SEP}(?:pro|про){SEP}{PLUS_MOD}", [256, 512], "Redmi Note 14 Pro Plus"),
    ("Redmi Note 14 Pro", "android", rf"\b(?:redmi|редми)?{SEP}(?:note|ноут|нот){SEP}14{SEP}(?:pro|про)\b(?!{SEP}{PLUS_MOD})", [128, 256, 512], "Redmi Note 14 Pro"),
    ("Redmi Note 14", "android", rf"\b(?:redmi|редми)?{SEP}(?:note|ноут|нот){SEP}14\b{NO_SUFFIX}", [128, 256], "Redmi Note 14"),

    ("Redmi Note 13 Pro Plus", "android", rf"\b(?:redmi|редми)?{SEP}(?:note|ноут|нот){SEP}13{SEP}(?:pro|про){SEP}{PLUS_MOD}", [256, 512], "Redmi Note 13 Pro Plus"),
    ("Redmi Note 13 Pro", "android", rf"\b(?:redmi|редми)?{SEP}(?:note|ноут|нот){SEP}13{SEP}(?:pro|про)\b(?!{SEP}{PLUS_MOD})", [128, 256, 512], "Redmi Note 13 Pro"),
    ("Redmi Note 13", "android", rf"\b(?:redmi|редми)?{SEP}(?:note|ноут|нот){SEP}13\b{NO_SUFFIX}", [128, 256], "Redmi Note 13"),

    ("Xiaomi 14T Pro", "android", rf"\b(?:xiaomi|сяоми|ксяоми|mi|ми)?{SEP}14{TIGHT_SEP}(?:t|т){SEP}(?:pro|про)\b", [256, 512, 1024], "Xiaomi 14T Pro"),
    ("Xiaomi 14T", "android", rf"\b(?:xiaomi|сяоми|ксяоми|mi|ми)?{SEP}14{TIGHT_SEP}(?:t|т)\b(?!\.){NO_SUFFIX}", [256, 512], "Xiaomi 14T"),
    ("Xiaomi 14", "android", rf"(?<!redmi\s)(?<!редми\s)(?<!note\s)(?<!ноут\s)(?<!нот\s)\b(?:xiaomi|сяоми|ксяоми|mi|ми){SEP}14\b{NO_SUFFIX}", [256, 512], "Xiaomi 14"),
    ("Xiaomi 13T Pro", "android", rf"\b(?:xiaomi|сяоми|ксяоми|mi|ми)?{SEP}13{TIGHT_SEP}(?:t|т){SEP}(?:pro|про)\b", [256, 512, 1024], "Xiaomi 13T Pro"),
    ("Xiaomi 13T", "android", rf"\b(?:xiaomi|сяоми|ксяоми|mi|ми)?{SEP}13{TIGHT_SEP}(?:t|т)\b(?!\.){NO_SUFFIX}", [256], "Xiaomi 13T"),
    ("Xiaomi 13", "android", rf"(?<!redmi\s)(?<!редми\s)(?<!note\s)(?<!ноут\s)(?<!нот\s)\b(?:xiaomi|сяоми|ксяоми|mi|ми){SEP}13\b{NO_SUFFIX}", [128, 256, 512], "Xiaomi 13"),

    ("Poco F7 Pro", "android", rf"\b(?:poco|поко){SEP}(?:f|ф){SEP}7{SEP}(?:pro|про)\b", [256, 512], "Poco F7 Pro"),
    ("Poco F7", "android", rf"\b(?:poco|поко){SEP}(?:f|ф){SEP}7\b{NO_SUFFIX}", [256, 512], "Poco F7"),
    ("Poco F6 Pro", "android", rf"\b(?:poco|поко){SEP}(?:f|ф){SEP}6{SEP}(?:pro|про)\b", [256, 512], "Poco F6 Pro"),
    ("Poco F6", "android", rf"\b(?:poco|поко){SEP}(?:f|ф){SEP}6\b{NO_SUFFIX}", [256, 512], "Poco F6"),
    ("Poco F5", "android", rf"\b(?:poco|поко){SEP}(?:f|ф){SEP}5\b{NO_SUFFIX}", [256], "Poco F5"),

    ("Poco X7 Pro", "android", rf"\b(?:poco|поко){SEP}(?:x|х){SEP}7{SEP}(?:pro|про)\b", [256, 512], "Poco X7 Pro"),
    ("Poco X7", "android", rf"\b(?:poco|поко){SEP}(?:x|х){SEP}7\b{NO_SUFFIX}", [128, 256, 512], "Poco X7"),
    ("Poco X6 Pro", "android", rf"\b(?:poco|поко){SEP}(?:x|х){SEP}6{SEP}(?:pro|про)\b", [256, 512], "Poco X6 Pro"),
    ("Poco X6", "android", rf"\b(?:poco|поко){SEP}(?:x|х){SEP}6\b{NO_SUFFIX}", [256, 512], "Poco X6"),

    # --- GOOGLE PIXEL (7–9 серии) ---
    ("Pixel 9 Pro XL", "android", rf"\b(?:pixel|пиксель){SEP}9{SEP}(?:pro|про){SEP}(?:xl|хл)\b", [128, 256, 512, 1024], "Pixel 9 Pro XL"),
    ("Pixel 9 Pro", "android", rf"\b(?:pixel|пиксель){SEP}9{SEP}(?:pro|про)\b(?!{SEP}(?:xl|хл))", [128, 256, 512], "Pixel 9 Pro"),
    ("Pixel 9a", "android", rf"\b(?:pixel|пиксель){SEP}9{TIGHT_SEP}(?:a|а)\b", [128, 256], "Pixel 9a"),
    ("Pixel 9", "android", rf"\b(?:pixel|пиксель){SEP}9\b{NO_SUFFIX}", [128, 256], "Pixel 9"),

    ("Pixel 8 Pro", "android", rf"\b(?:pixel|пиксель){SEP}8{SEP}(?:pro|про)\b", [128, 256, 512], "Pixel 8 Pro"),
    ("Pixel 8a", "android", rf"\b(?:pixel|пиксель){SEP}8{TIGHT_SEP}(?:a|а)\b", [128, 256], "Pixel 8a"),
    ("Pixel 8", "android", rf"\b(?:pixel|пиксель){SEP}8\b{NO_SUFFIX}", [128, 256], "Pixel 8"),
    ("Pixel 7 Pro", "android", rf"\b(?:pixel|пиксель){SEP}7{SEP}(?:pro|про)\b", [128, 256, 512], "Pixel 7 Pro"),
    ("Pixel 7a", "android", rf"\b(?:pixel|пиксель){SEP}7{TIGHT_SEP}(?:a|а)\b", [128], "Pixel 7a"),
    ("Pixel 7", "android", rf"\b(?:pixel|пиксель){SEP}7\b{NO_SUFFIX}", [128, 256], "Pixel 7"),
]

ANDROID_BRAND_WORDS = [
    r"\brealme\b", r"\bреалми\b", r"\bredmi\b", r"\bредми\b", r"\bxiaomi\b", r"\bсяоми\b",
    r"\bксяоми\b", r"\bpoco\b", r"\bпоко\b", r"\bsamsung\b", r"\bсамсунг\b", r"\bgalaxy\b",
    r"\bhonor\b", r"\bхонор\b", r"\bhuawei\b", r"\bхуавей\b", r"\binfinix\b", r"\bинфиникс\b",
    r"\btecno\b", r"\bтекно\b", r"\boppo\b", r"\bvivo\b", r"\boneplus\b", r"\bnote\b", r"\bноут\b", r"\bнот\b",
    r"\bpixel\b", r"\bпиксель\b", r"\bgoogle\b", r"\bblackview\b", r"\bcubot\b", r"\bdoogee\b",
    r"\bumidigi\b", r"\bmeizu\b", r"\biqoo\b", r"\bmotorola\b", r"\bmoto\b", r"\bzte\b",
    r"\bnubia\b", r"\bnothing\b", r"\bsony\b", r"\bxperia\b", r"\bnokia\b", r"\basus\b",
    r"\blenovo\b", r"\bulefone\b", r"\boukitel\b", r"\boscal\b", r"\bitel\b", r"\bcmf\b",
]

# Бренды, которых ВООБЩЕ нет в MODELS_WHITELIST (если такой бренд указан в заголовке или параметрах — из body модель не берём!)
EXCLUSIVE_NON_WHITELIST_BRAND_RE = re.compile(
    r"\b(?:honor|хонор|huawei|хуавей|realme|реалми|infinix|инфиникс|tecno|текно|oppo|vivo|"
    r"oneplus|blackview|cubot|doogee|umidigi|meizu|iqoo|motorola|moto|zte|nubia|nothing|"
    r"sony|xperia|nokia|нокиа|asus|zenfone|lenovo|ulefone|oukitel|oscal|itel|cmf|htc|lg|alcatel|tcl)\b"
)

# Явно неподдерживаемые линейки/поколения в заголовке (чтобы не подтягивать чужую модель из body/SEO)
UNSUPPORTED_TITLE_MODEL_RE = re.compile(
    r"\b(?:iphone|айфон|айф|apple)\s*(?:4s?|5[sc]?|6s?|7|8|x|х|10|17[eе]?|18|air)\b(?!\s*(?:s|r|с|р))"
    r"|\b(?:redmi|редми)\s*(?:a\s*\d+|note\s*(?:[1-9]|10|11|12|15)\b|(?:[1-9]|10|11|12)\s*[acx]?\b|1[345]\s*[acx]\b)"
    r"|\b(?:poco|поко)\s*(?:[cm]\s*\d+|f\s*[1-489]|x\s*[1-589])\b"
    r"|\b(?:xiaomi|mi)\s*(?:[1-9]|10|11|12|15|17)\b"
    r"|\b(?:samsung|самсунг|galaxy)\s*(?:s\s*(?:[3-9]|10|20|21|26)|a\s*(?:0\d|1\d|2\d|3\d|4\d|5[0-37]|7\d|8\d)|[mj]\s*\d+|z\s*(?:flip|fold)|note\s*\d+)\b"
    r"|\b(?:pixel|пиксель)\s*(?:[1-6]|10)\b"
)

NON_APPLE_PARAM_BRANDS = (
    "xiaomi", "redmi", "realme", "samsung", "poco", "honor", "huawei",
    "tecno", "infinix", "oppo", "vivo", "oneplus", "google", "pixel",
    "motorola", "sony", "nokia", "asus", "lenovo", "zte", "nubia",
    "meizu", "nothing", "blackview", "cubot", "doogee", "umidigi",
    "oukitel", "ulefone", "iqoo", "itel", "alcatel", "tcl",
)

SMARTWATCH_SPAN_RE = re.compile(
    r"\b(?:(?:apple|galaxy|samsung|huawei|xiaomi|redmi|pixel|honor|amazfit)\s+watch"
    r"|watch\s*(?:se|gt|ultra|series|fit|active|classic|\d)"
    r"|эпл\s*вотч|вотч\s*(?:se|се|ультра|\d)"
    r"|смарт[\s\-]*час\w*|умн\w+\s+час\w*)"
    r"(?:[\s\-_.()]*(?:se|се|gt|pro|про|ultra|ультра|classic|series|поколен\w*|gen|\d{1,2}|\d{2}\s*(?:mm|мм)))*"
)

BUNDLE_WATCH_OR_TABLET_TITLE_RE = re.compile(
    r"(?:\+|\bи\b|\bплюс\b|\bс\b|\bвместе\s+с\b)\s*"
    r"(?:(?:apple|galaxy|samsung|huawei|xiaomi|redmi|pixel)?\s*(?:watch|вотч)|смарт[\s\-]*час\w*|час(?:ы|ами)\b|ipad\b|айпад\b|планшет\w*)"
)

STANDALONE_WATCH_OR_TABLET_TITLE_RE = re.compile(
    r"^\s*(?:(?:apple|galaxy|samsung|huawei|xiaomi|redmi|pixel)\s+watch|watch\s+(?:se|gt|ultra|series|\d)|смарт[\s\-]*час\w*|умн\w+\s+час\w*|ipad\b|айпад\b)"
)

ACCESSORY_TITLE_PATTERNS = [
    r"^\s*(?:чехол|стекло|защитное\s+стекло|коробка|кабель|провод|зарядка|блок|наушники|airpods|аирподс)\b",
    r"\bчехол\s+(?:на|для|от)\b",
    r"\bстекло\s+(?:на|для)\b",
    r"\bкоробка\s+от\b",
]

RENTAL_PATTERNS = [
    r"\bаренда\b",
    r"\bпрокат\b",
]

BUY_INTENT_TITLE_START = r"^\s*(?:куплю|ищу|сниму|возьму)\b"

OLD_APPLE_100_BAT_MODELS = {
    "iPhone XR", "iPhone XS", "iPhone XS Max",
    "iPhone SE 2020", "iPhone SE 2022",
    "iPhone 11", "iPhone 11 Pro", "iPhone 11 Pro Max",
    "iPhone 12 mini", "iPhone 12", "iPhone 12 Pro", "iPhone 12 Pro Max",
}


# ================= 4. МАРКЕРЫ БАНА, РЕМОНТА И ДЕФЕКТОВ =================
ACCESSORY_NOUNS = (
    r"(?:защитн\w*\s+стекл\w*|защитк\w*|бронестекл\w*|бронепленк\w*|гидрогел\w*|пленк\w*|"
    r"чехол\w*|чехл\w*|кабел\w*|провод\w*|шнур\w*|ремеш\w*|бампер\w*)"
)

HARMLESS_PHRASES_REGEX = re.compile(
    rf"\b{ACCESSORY_NOUNS}\s+(?:под\s+замену|тресну\w*|разби\w*|лопну\w*|копия|реплика|неоригинал\w*|не\s+оригинал\w*|с\s+трещин\w*|в\s+трещин\w*|в\s+плохом\s+состоянии)\b"
    rf"|\b(?:под\s+замену|тресну\w*|разбит\w*|лопну\w*|скол\w*|царапин\w*)\s+(?:на\s+|в\s+|по\s+)?{ACCESSORY_NOUNS}\b"
    rf"|\bтрещин\w*\s+(?:на|в|по)\s+{ACCESSORY_NOUNS}\b"
    r"|\b(?:копия|реплика)\s+(?:чека|гаранти\w*|чехл\w*|коробк\w*|наушник\w*|кабел\w*|блока|зарядк\w*)\b"
    r"|\b(?:чехол|коробка|кабель|провод|блок|зарядка|наушники)\s+(?:копия|реплика|не\s+оригинал\w*|неоригинал\w*)\b"
    r"|\b(?:доступ|пароль|аккаунт|номер|влагозащит\w*)\s+восстановлен\w*\b"
    r"|\bвосстановлен\w*\s+(?:и\s+усилен\w*\s+)?влагозащит\w*\b"
    r"|\b(?:за\s+(?:конкретные|найденные)|если\s+найдете)\s+(?:дефект\w*|нюанс\w*|косяк\w*)\b"
)

DIRECT_DEAD_MARKERS = [
    "на запчасти", "под запчасти", "на восстановление", "под восстановление",
    "требует ремонта", "нуждается в ремонте", "режим восстановления",
    "не включается", "не работает", "не заряжается",
    "перестал работать экран", "перестал работать дисплей", "потух экран", "черный экран",
    "надо менять дисплей", "надо менять экран", "нужно менять дисплей", "нужно менять экран",
    "экран под замену", "дисплей под замену", "матрица под замену",
    "корпус под замену", "крышка под замену", "плата под замену",
    "шлейф под замену", "камера под замену", "акб под замену", "батарея под замену",
    "проблема в порте", "проблема с гнездом", "разъем под замену", "гнездо под замену",
    "отходит зарядка", "только через magsafe",
    "не реагирует на касания", "не реагирует на касание", "не работает сенсор", "не работает тач",
    "плохо реагирует экран", "плохо реагирует сенсор", "плохо реагирует тач", "глючит сенсор", "живет своей жизнью",
    "мертвая зона", "не работает часть экрана", "часть дисплея не работает",
    "порван шлейф", "проблема со шлейфом", "поплыл экран", "перезагружается сам",
    "пропадает яблоко", "горит яблоко", "висит на яблоке", "ошибка при включении",
    "не видит сим", "нет сети", "сеть недоступна",
    "не работает face", "не работает фейс", "не работает фэйс",
    "перестал работать face", "перестал работать фейс", "перестал работать фэйс",
    "face не рабочий", "фейс не рабочий", "фэйс не рабочий", "face id не работает", "фейс айди не работает", "фэйс айди не работает",
    "без face id", "без фейс", "без фэйс", "не работает отпечаток", "не работает touch id",
    "не оплачен", "неоплачен", "не выплачен", "невыплачен",
    "в лизинге", "телефон в залоге", "оформим в рассрочку", "продажа в рассрочку",
    "в кредит без",
    "короткое замыкание", "плата в кз", "кз на плате",
    "только обмен", "обмен только",
]

CATASTROPHIC_DROP_RE = re.compile(
    r"\bупал\w*\s+с\s+\d+\s*(?:-?(?:го|ого|й))?\s*этаж\w*"
    r"|\bв\s+шахт\w*\s+лифт\w*"
    r"|\bпереехал\w*\s+машин\w*"
    r"|\bпадени\w*\s+на\s+(?:плитк\w*|асфальт\w*|бетон\w*)[^.!?\n]{0,40}результат\s+на\s+(?:задн\w*\s+крышк\w*|экран\w*|диспле\w*|корпус\w*)"
)

NEGATABLE_DEAD_MARKERS = [
    "битая крышка", "битый экран", "битый дисплей", "бито заднее стекло", "побито заднее стекло", "экран побит",
    "битый", "битая", "бито",
    "разбит", "разбита", "разбито", "разбитый", "разбитая",
    "трещина", "трещины", "трещин", "трещинка", "трещинки", "микротрещина", "микро трещина",
    "треснут", "треснута", "треснуто", "треснутый", "треснул", "треснула", "треснуло",
    "утопленник", "после воды", "залит",
    "полоса на экране", "полосы на экране", "на экране полоса", "пятно на экране", "пятна на экране",
    "выгорание", "выгорания", "выгорел",
    "материнская плата", "бутлуп", "донор",
    "трейд ин", "trade in",
]

REPAIR_BAN_MARKERS = [
    "менялся экран", "экран менялся", "замена экрана", "экран был заменен", "заменен экран",
    "дисплей менялся", "менялся дисплей", "замена дисплея", "дисплей был заменен", "заменен дисплей",
    "копия", "реплика", "муляж",
    "реф", "восстановленный", "mdm", "мдм", "байпас", "bypass",
]

BATTERY_REPLACED_MARKERS = [
    "замена акб", "замена батареи", "замена аккумулятора",
    "менялся акб", "менялась акб", "акб менялся", "акб менялась",
    "менял акб", "поменял акб", "поменяли акб", "заменил акб", "заменили акб",
    "акб заменен", "акб заменена", "акб поменян", "акб поменяна",
    "поставил новый акб", "поставлен новый акб", "установлен новый акб", "новый акб", "новая акб", "акб новый", "акб новая",
    "менялся аккумулятор", "аккумулятор менялся", "менял аккумулятор",
    "поменял аккумулятор", "заменил аккумулятор", "заменен аккумулятор", "заменили аккумулятор",
    "новый аккумулятор", "аккумулятор новый", "аккумулятор стоит новый", "заменен на новый",
    "новая батарея", "новая оригинальная батарея", "батарея новая",
    "заменена батарея", "батарея заменена", "батарея менялась",
    "менял батарею", "поменял батарею", "поменяли батарею", "заменил батарею",
    "заменили батарею", "батарея поменяна", "установлена новая батарея",
    "поставили новую батарею", "усиленная батарея", "усиленный акб", "усиленный аккумулятор",
    "неоригинальная батарея", "неоригинальную батарею", "неоригинальный аккумулятор", "неоригинальный акб",
    "акб с донора",
]

# Гибкий паттерн замены АКБ внутри одной клаузы (например: «акб 100% менялся на оригинал», «когда была батарея 78% поменял на новую»)
_BAT_REPLACED_CLAUSE_RE = re.compile(
    r"\b(?:акб|акк|акум\w*|аккумулятор\w*|батаре\w*)\b"
    r"(?![^.!?\n]{0,25}\b(?:не\s+менял\w*|не\s+замен\w*|родн\w+|заводск\w+)\b)"
    r"[^.!?\n]{0,30}"
    r"\b(?:менял\w*|поменял\w*|замен\w*|нов(?:ый|ая|ое|ую)|усилен\w*|неоригинал\w*|не\s+оригинал\w*)\b"
    r"|\b(?:менял\w*|поменял\w*|замен\w*|замена|стоит\s+нов\w*|установлен\w*\s+нов\w*)\b"
    r"(?<!не\sменял)(?<!не\sзаменил)"
    r"[^.!?\n]{0,25}"
    r"\b(?:акб|акк|акум\w*|аккумулятор\w*|батаре\w*)\b"
)

_BAT_SERVICE_UNKNOWN_RE = re.compile(
    r"\b(?:ошибк\w*\s+(?:акб|аккумулятор\w*|батаре\w*|емкост\w*)|"
    r"неизвестн\w*\s+детал\w*\s*(?:акб|аккумулятор\w*|батаре\w*)?|"
    r"не\s+(?:видно|показывает|отображает\w*)\s+(?:состояни\w*|емкост\w*|процент\w*)\s*(?:акб|аккумулятор\w*|батаре\w*)?|"
    r"требуется\s+обслуживани\w*\s*(?:акб|аккумулятор\w*|батаре\w*)?)\b"
)

_HISTORICAL_BAT_BEFORE_REPLACE_RE = re.compile(
    r"\bкогда\s+(?:была|был|было|стала|стал|упала\s+до|опустилась\s+до)\s*"
    r"(?:батаре\w*|акб|аккумулятор\w*|акк|акум\w*|емкост\w*)?\s*\d{2,3}\s*%?"
    r"|\b(?:батаре\w*|акб|аккумулятор\w*)\s+(?:была|был)\s+\d{2,3}\s*%?\s*(?:,\s*|\s+)(?:поменял\w*|заменил\w*)"
    r"|\bпри\s+\d{2,3}\s*%\s*(?:батаре\w*|акб|аккумулятор\w*)?\s*(?:поменял\w*|заменил\w*)"
    r"|\b(?:до\s+замены|старая\s+(?:батаре\w*|акб))\s*[^\d.!?\n]{0,15}\d{2,3}\s*%?"
)

LIGHT_COSMETIC_MARKERS = [
    "потертости", "потёртости", "потертость", "потёртость",
    "микроцарапины", "микроцарапина", "мелкие царапины", "следы от чехла",
    "следы использования", "следы эксплуатации", "точки от чехла",
]

HEAVY_COSMETIC_MARKERS = [
    "скол", "сколы", "сколов", "сколами",
    "глубокие царапины", "царапины на экране", "царапина на экране", "царапины по экрану",
    "вмятина", "вмятины", "коцки", "коцка", "коцак", "коцок", "покоцан", "покоцана",
    "требует внимания",
]


# ================= 5. ВСПОМОГАТЕЛЬНЫЕ ФУНКЦИИ ОТРИЦАНИЙ =================
_COMPILED_MODELS_WHITELIST = [
    (m_id, m_type, re.compile(regex), mem_list, q_str)
    for m_id, m_type, regex, mem_list, q_str in MODELS_WHITELIST
]
_COMPILED_ANDROID_BRAND_RES = [re.compile(w) for w in ANDROID_BRAND_WORDS]


def strip_harmless_phrases(text):
    return HARMLESS_PHRASES_REGEX.sub(" ", clean_text(text))


def _has_direct_marker_stripped(t_stripped, marker):
    return bool(re.search(rf"\b{re.escape(marker)}\b", t_stripped))


def has_direct_marker(text, marker):
    return _has_direct_marker_stripped(strip_harmless_phrases(text), marker)


IRRELEVANT_NEGATIONS_REGEX = re.compile(
    r"\b(?:торга|обмена|бартера|коробки|комплекта|зарядки|зарядного|блока|кабеля|шнура|чехла|наушников|доставки|пересыла|почты|спешки|времени)\s+(?:нет|нету)\b"
    r"|\b(?:нет|нету|без)\s+(?:нарекани\w*|проблем|вопросов|торга|обмена|бартера|коробки|комплекта|зарядки|зарядного|блока|кабеля|шнура|чехла|наушников|доставки|времени|смысла)\b"
    r"|\bне\s+(?:больш\w*|сильн\w*|критичн\w*|дорог\w*|срочн\w*|перекуп\w*|спешу|тороплюсь|торгуюсь|меняю|обмениваю|интерисует|интересует|интересен|рассматриваю|отправляю|отправиляю|высылаю|предлагать|беспокоить|читаю|отвечаю|тратьте|мешает|влияет|влияют|разрастаются)\b"
)


def _extract_effective_prefix_clause(prefix):
    clause = re.split(r"[.!?\n;]", prefix)[-1]
    clause = re.split(r"(?:,\s*|\s+)(?:но|однако|зато|правда|только|кроме|а(?!\s+также))\b", clause)[-1]
    clause = IRRELEVANT_NEGATIONS_REGEX.sub(" ", clause)
    # Если после отрицания идёт утвердительный глагол наличия («без ремонтов присутствуют царапины», «трещин нет, есть скол»)
    clause = re.split(r"(?<!не\s)\b(?:присутству\w*|имеют\w*|имеет\w*|есть|появил\w*|вылез\w*)\s+", clause)[-1]
    # Разбиваем по запятой, если перед запятой нет перечисления вида «без царапин, ...»
    if "," in clause:
        parts = clause.split(",")
        tail = parts[-1]
        prev = parts[-2]
        if not re.search(r"\b(?:без|нет|нету|ни|никаких)\s+[а-яa-z0-9\s\-]{1,30}$", prev) or re.search(
            r"\b(?:менял\w*|поменял\w*|замен\w*|вскрывал\w*|разбирал\w*|работает|горит)\b", tail
        ):
            clause = tail
    return clause


_NEG_PREFIX_RE = re.compile(
    r"\b(?:без|не|нет|нету|ни|никаких|никакого|никакой|ноль|"
    r"отсутствуют|отсутствует|ничего\s+не|ни\s+разу\s+не|никогда\s+не|нужно\s+без)\b"
)
_NEG_AFTER_RE = re.compile(
    r"^(?![^.!?\n;]{0,35}\b(?:но|однако|зато|правда|только|кроме)\b)"
    r"(?:\s*(?:и|,|/|или|ни|по|на|в|у|с|со|после|от|при|вообще|каких[\s\-]*либо)\s*[а-яa-z0-9\-]+|\s+[а-яa-z0-9\-]+){0,4}\s*"
    r"\b(?:не\s+было|нет|нету|ноль|не\s+обнаруж\w*|не\s+име\w*|отсутству\w*|"
    r"не\s+менял\w*|не\s+делал\w*|не\s+привлекал\w*|не\s+наблюда\w*|не\s+замечен\w*)\b"
)


def _has_marker_without_negation_stripped(t, marker):
    if marker not in t:
        return False
    for m in re.finditer(rf"\b{re.escape(marker)}\b", t):
        start_idx = m.start()
        end_idx = m.end()

        prefix = t[max(0, start_idx - 65):start_idx]
        clause = _extract_effective_prefix_clause(prefix)

        if _NEG_PREFIX_RE.search(clause):
            continue

        suffix = t[end_idx:min(len(t), end_idx + 55)]
        suffix_clause = re.split(r"[.!?\n;,]", suffix)[0]
        suffix_clause = re.split(r"\s+(?:но|однако|зато|правда|только|кроме)\b", suffix_clause)[0]
        suffix_clause = IRRELEVANT_NEGATIONS_REGEX.sub(" ", suffix_clause)
        if _NEG_AFTER_RE.search(suffix_clause):
            continue

        return True

    return False


def has_marker_without_negation(text, marker):
    return _has_marker_without_negation_stripped(strip_harmless_phrases(text), marker)


def _has_regex_without_negation_stripped(t, pattern):
    for m in re.finditer(pattern, t):
        matched_str = m.group(0)
        start_idx, end_idx = m.start(), m.end()
        prefix = t[max(0, start_idx - 60):start_idx]
        clause = _extract_effective_prefix_clause(prefix)
        if _NEG_PREFIX_RE.search(clause):
            continue

        if not re.search(r"\b(?:не|нет|нету|без)\b", matched_str):
            suffix = t[end_idx:min(len(t), end_idx + 50)]
            suffix_clause = re.split(r"[.!?\n;,]", suffix)[0]
            suffix_clause = IRRELEVANT_NEGATIONS_REGEX.sub(" ", suffix_clause)
            if _NEG_AFTER_RE.search(suffix_clause):
                continue
        return True
    return False


def _has_regex_without_negation(text, pattern):
    return _has_regex_without_negation_stripped(strip_harmless_phrases(text), pattern)


def check_ad_parameters_defects(ad_params):
    if not ad_params:
        return None, None

    for p in ad_params:
        p_key = str(p.get("p") or "").lower()
        p_label = str(p.get("pl") or "").lower()
        p_val = str(p.get("vl") or p.get("v") or "").lower().strip()

        if not p_val:
            continue

        is_state_or_defect_param = (
            p_key in (
                "condition", "state", "phablet_phones_state", "mobile_phones_state",
                "defects", "phablet_phones_defects", "mobile_phones_defects", "damage",
            )
            or any(w in p_label for w in ("состояние", "дефект", "нюанс", "неисправн", "работоспособн", "поврежд"))
        )

        if not is_state_or_defect_param:
            continue

        if any(bad in p_val for bad in ("требует ремонта", "на запчасти", "неисправн", "не работает", "не включается")):
            return "ban", f"Параметр Куфара «{p.get('pl') or p_key}»: {p_val}"

        if any(ok in p_val for ok in ("без дефект", "нет дефект", "отличное", "идеальное", "хорошее", "новое", "б/у")):
            continue

        if any(def_w in p_val for def_w in ("дефект", "нюанс", "поврежд", "разбит", "трещин", "скол", "царапин", "выгоран")) or (
            ("дефект" in p_label or "поврежд" in p_label) and p_val in ("да", "есть", "имеются", "присутствуют", "1", "true")
        ):
            return "defect", f"параметр «{p_val}» (-8%)"

    return None, None


# ================= 6. ИЗВЛЕЧЕНИЕ АКБ И ПРИЗНАКА ЗАМЕНЫ =================
def strip_secondary_device_mentions(text):
    t = text
    # Обмен, переход на другой телефон, покупка нового, профиль, аксессуары от другой модели
    patterns = [
        r"\bобмен\s*:\s*[^.!?\n]+(?:\n(?![^\n]*\b(?:продам|продаю|акб|состояние)\b)[^\n]+)?",
        r"\bобменяю\s+(?:свой\s+)?[а-яa-z0-9\s\-+]{1,30}?\s+на\s+[^.!?\n]{1,90}",
        r"\b(?:возможен\s+|интересует\s+|рассмотрю\s+|в\s+приоритете\s+|если\s+|к\s+)?обмен\w*\s+"
        r"(?:интересует\s+|возможен\s+|заинтересует\s+|только\s+|то\s+|предложить\s+)?(?:на\s+)?[^.!?\n]{1,95}",
        r"\b(?:переш(?:ел|ла|ли)|перехожу|переход\w*|по\s+причине\s+(?:перехода|покупки)|в\s+связи\s+с\s+покупкой|подарили)\s+"
        r"(?:себе\s+|жене\s+|мужу\s+)?(?:на\s+|нов\w+\s+)?[^.!?\n]{1,65}",
        r"\b(?:смотрите\s+в\s+профиле|в\s+профиле\s+есть|не\s+путать\s+с|в\s+отличие\s+от|"
        r"чехол\s+(?:от|на|для)|стекло\s+(?:от|на|для)|коробка\s+только\s+от)\s+[^.!?\n]{1,65}",
    ]
    for pat in patterns:
        t = re.sub(pat, " ", t)
    return t


_NON_BAT_100_RE = re.compile(
    r"\b100\s*%\s*(?:оригинал\w*|ориг\b|рабоч\w*|исправн\w*|цел\w*|гарант\w*|совпад\w*|предоплат\w*)"
    r"|\b(?:оригинал\w*|исправен|рабочий|работает|состояние)\s+(?:на\s+)?100\s*%"
    r"|\bна\s+100\s*%\s*(?:оригинал\w*|рабоч\w*|исправн\w*|готов\w*|уверен\w*)?"
    r"|\bот\s+100\s*%?\s+до\s+0\b"
    r"|\b(?:скидк\w*|рассрочк\w*|предоплат\w*|первый\s+взнос|заряд\w*\s+за\s+\d+\s*мин)[^\d%\n]{0,15}\d{1,3}\s*%"
)


def extract_battery_info(text, allow_standalone_pct=True):
    """Возвращает (battery_health, battery_replaced, battery_service_or_unknown, battery_note)."""
    raw_clean = clean_text(strip_seo_spam(text))
    # Убираем блок описания смарт-часов, если он есть, чтобы не взять АКБ часов
    t_no_watch = re.sub(
        r"\b(?:apple|galaxy|samsung)\s+watch[^\n]*\n(?:[^\n]*\n){0,3}",
        " ",
        raw_clean,
    )
    t_no_sec = strip_secondary_device_mentions(t_no_watch)
    t_no_sec_stripped = HARMLESS_PHRASES_REGEX.sub(" ", t_no_sec)

    bat_replaced = any(_has_marker_without_negation_stripped(t_no_sec_stripped, bm) for bm in BATTERY_REPLACED_MARKERS)
    if not bat_replaced and _has_regex_without_negation_stripped(t_no_sec_stripped, _BAT_REPLACED_CLAUSE_RE):
        bat_replaced = True
    if not bat_replaced and re.search(r"\bкогда\s+была\s+(?:батаре\w*|акб|аккумулятор\w*)\s*\d{2,3}\s*%?\s*(?:поменял\w*|заменил\w*)", t_no_sec):
        bat_replaced = True

    bat_service = _has_regex_without_negation_stripped(t_no_sec_stripped, _BAT_SERVICE_UNKNOWN_RE)
    if re.search(r"\bне\s+(?:видно|показывает|отображает\w*)\s+(?:состояни\w*|емкост\w*)\s*(?:акб|аккумулятор\w*|батаре\w*)\b", t_no_sec):
        bat_service = True

    # Вырезаем исторический процент ДО замены («когда была батарея 78% поменял на новую») и «100% оригинал»
    t_bat = _HISTORICAL_BAT_BEFORE_REPLACE_RE.sub(" ", t_no_sec)
    t_bat = _NON_BAT_100_RE.sub(" ", t_bat)

    val = None

    # 1. Ключевое слово АКБ -> число (50..100)
    m = re.search(
        r"\b(?:максимальн\w*\s+емкост\w*|остаточн\w*\s+емкост\w*|состояни\w*\s+(?:акб|аккумулятор\w*|батаре\w*)|"
        r"объем\s+аккумулятор\w*|остаток\s+(?:акб|аккумулятор\w*|батаре\w*)|"
        r"акб|акк|акум\w*|аккум\w*|аккумулятор\w*|батаре\w*|емкост\w*|battery(?:\s*health)?)"
        r"[^\d.!?\n]{0,28}?\b(5\d|6\d|7\d|8\d|9\d|100)\b"
        r"(?:\s*(?:[-—]?\s*%|проц\w*)|(?!\s*(?:гб|gb|гиг\w*|тб|tb|р\b|руб|byn|дол|\$|mah|мач|вт|w\b|цикл\w*|гц|hz|мп|mp|мм|mm|дн|мес|лет|год)))",
        t_bat,
    )
    if m:
        cand = int(m.group(1))
        # Защита от случайного захвата 64 (память) без знака %
        after_span = t_bat[m.start(1):min(len(t_bat), m.end(1) + 12)]
        if cand != 64 or re.search(r"%|проц", after_span) or re.search(r"(?:акб|акк|аккумулятор\w*|батаре\w*)\s*[:\-—]?\s*64\b", m.group(0)):
            val = cand

    # 2. Число -> ключевое слово АКБ («79% батареи», «77 % акб», «80 процентов аккумулятор», «73 акб»)
    if val is None:
        m2 = re.search(
            r"\b(5\d|6\d|7\d|8\d|9\d|100)\s*(?:%\s*|проц\w*\s+)?"
            r"(?:[-—:]\s*)?(?:акб|акк\b|акум\w*|аккум\w*|аккумулятор\w*|батаре[яиюей]\w*|емкост\w*)\b",
            t_bat,
        )
        if m2:
            # Для формы без % требуем явный маркер акб/аккум сразу после числа
            raw_m2 = m2.group(0)
            if "%" in raw_m2 or "проц" in raw_m2 or re.search(r"\b\d{2,3}\s*(?:акб|акк|акум|аккум)", raw_m2):
                val = int(m2.group(1))

    # 3. Отдельно стоящие «77 %» / «80 %» в заголовке или тексте iPhone
    if val is None and allow_standalone_pct:
        for m3 in re.finditer(r"(?<!/)\b(6\d|7\d|8\d|9\d|100)\s*%", t_bat):
            cand = int(m3.group(1))
            before = t_bat[max(0, m3.start() - 25):m3.start()]
            after = t_bat[m3.end():min(len(t_bat), m3.end() + 25)]
            if re.search(r"\b(?:скидк\w*|предоплат\w*|рассрочк\w*|до|взнос|заряд\w*|зрен\w*|яркост\w*|громкост\w*)\s*$", before):
                continue
            if re.search(r"^\s*(?:оригинал\w*|рабоч\w*|исправн\w*|предоплат\w*|годовых)", after):
                continue
            val = cand
            break

    if val is not None and not (50 <= val <= 100):
        val = None

    # Если явно написано «не видно состояние аккумулятора» и цифр нет — health остаётся None
    note_parts = []
    if val is not None:
        note_parts.append(f"{val}%")
    if bat_replaced:
        note_parts.append("заменен")
    if bat_service:
        note_parts.append("ошибка/неизвестная деталь АКБ")
    bat_note = ", ".join(note_parts) if note_parts else None

    return val, bat_replaced, bat_service, bat_note


def extract_battery_health(text):
    t = clean_text(text)
    has_android_only = any(re.search(w, t) for w in ANDROID_BRAND_WORDS) and not re.search(r"\b(?:iphone|айфон|apple|ios|icloud)\b", t)
    val, _, _, _ = extract_battery_info(text, allow_standalone_pct=not has_android_only)
    return val


# ================= 7. ПРОВЕРКА КОНФЛИКТА МОДЕЛИ И ЖЁСТКОГО БАНА =================
def _find_models_in_text(cleaned_text, allow_apple=True):
    base = SMARTWATCH_SPAN_RE.sub(" ", cleaned_text)
    temp = base
    found = []
    for model_id, m_type, c_re, mem_list, query_str in _COMPILED_MODELS_WHITELIST:
        if m_type == "apple" and not allow_apple:
            continue
        m_obj = c_re.search(temp)
        if m_obj:
            orig = c_re.search(base)
            pos = orig.start() if orig else m_obj.start()
            found.append((model_id, m_type, mem_list, query_str, pos))
            temp = c_re.sub(" ", temp)
    unique_map = {}
    for item in found:
        if item[0] not in unique_map or item[4] < unique_map[item[0]][4]:
            unique_map[item[0]] = item
    res = list(unique_map.values())
    res.sort(key=lambda x: x[4])
    return res


def _detect_title_body_model_conflict(title_model_id, title_m_type, description):
    if not title_model_id or not description or not str(description).strip():
        return None
    desc_no_seo = strip_seo_spam(description)
    desc_clean = strip_secondary_device_mentions(clean_text(desc_no_seo))
    if not desc_clean.strip():
        return None

    has_apple_cue_desc = (
        title_m_type == "apple"
        or bool(re.search(r"\b(?:iphone|айфон|apple|ios|face\s*id|фейс|фэйс|icloud|айклауд)\b", desc_clean))
    )
    body_models = _find_models_in_text(desc_clean, allow_apple=has_apple_cue_desc)
    if not body_models:
        return None

    body_model_ids = [x[0] for x in body_models]
    # Если модель заголовка уже подтверждена в основном тексте описания — вторичные упоминания не считаем подменой,
    # кроме явного «продам/продаю <другая модель>» в самом начале текста без упоминания модели заголовка.
    if title_model_id in body_model_ids:
        return None

    other_models = [m for m in body_model_ids if m != title_model_id]
    if other_models:
        # Проверяем, что в тексте нет Android-ложного срабатывания S22/A54 на Apple без слова Samsung
        filtered_others = []
        for om in other_models:
            if title_m_type == "apple" and om.startswith("Samsung ") and not re.search(r"\b(?:samsung|самсунг|galaxy)\b", desc_clean):
                continue
            filtered_others.append(om)
        if filtered_others:
            return f"Конфликт модели: в заголовке {title_model_id}, в описании {filtered_others[0]}"
    return None


def _check_icloud_or_account_lock(full_clean):
    # 1. Явные маркеры блокировки iCloud / Apple ID / взлома мошенниками (всегда бан!)
    if re.search(r"\b(?:взломал\w*\s+мошенник\w*|мошенник\w*\s+(?:взломал\w*|заблокировал\w*)|заблокировал\w*\s+мошенник\w*)\b", full_clean):
        return "Блокировка аккаунта (взломали мошенники)"

    if re.search(
        r"\b(?:забыл\w*|утерян\w*|потерял\w*|не\s+помн\w*|не\s+знаю|нет)\b[^.!?\n]{0,30}"
        r"\b(?:парол\w*\s+от\s+)?(?:icloud|айклауд\w*|apple\s*id|апл\s*айди|эпл\s*айди|аппл\s*айди|аккаунт\w*|учетн\w*\s+запис\w*)\b",
        full_clean,
    ):
        # Исключаем «нет айклауда» / «нет аккаунта» (когда аккаунт отвязан)
        if not re.search(r"\bнет\s+(?:icloud|айклауд\w*|аккаунт\w*|учетн\w*)\b", full_clean) or re.search(r"\bпарол\w*\b", full_clean):
            return "Блокировка Apple ID / iCloud (забыт пароль)"

    if re.search(r"\b(?:забыт\w*|чуж\w*)\s+(?:icloud|айклауд\w*|apple\s*id|апл\s*айди|эпл\s*айди|аппл\s*айди)\b", full_clean):
        return "Блокировка Apple ID / iCloud (чужой/забытый аккаунт)"

    if re.search(r"\b(?:стоит\s+|телефон\s+|он\s+|висит\s+)?на\s+(?:icloud|айклауд\w*|apple\s*id|апл\s*айди|эпл\s*айди)\b", full_clean):
        return "Блокировка iCloud ('на айклауде')"

    if re.search(
        r"\b(?:блокировк\w*|в\s+блоке|залочен\w*)\s*(?:на\s+|по\s+)?(?:icloud|айклауд\w*|apple\s*id|апл\s*айди|эпл\s*айди)\b",
        full_clean,
    ):
        return "Блокировка iCloud / Apple ID"

    # 2. Общее упоминание iCloud / айклауд — разрешаем живые формулировки выхода/отвязки
    if re.search(r"\b(?:icloud|айклауд\w*)\b", full_clean):
        safe_icloud = re.search(
            r"\b(?:чист\w*|отвязан\w*|отвязал\w*|отвяжу|отвяжем|"
            r"выйду|выйдем|вышел|вышла|вышли|вывел\w*|выход\s+из|"
            r"выключен\w*|отключен\w*|сброшен\w*|сброшу|сбросим|удален\w*|удалил\w*|"
            r"свобод\w*|пуст\w*|мой|личный|родной|нет|нету|без)\b"
            r"[^.!?\n]{0,40}\b(?:icloud|айклауд\w*)\b"
            r"|\b(?:icloud|айклауд\w*)\b[^.!?\n]{0,45}"
            r"\b(?:чист\w*|отвязан\w*|отвязал\w*|отвяжу|отвяжем|"
            r"выйду|выйдем|вышел|вышла|вышли|вывел\w*|"
            r"выключен\w*|отключен\w*|сброшен\w*|сброшу|сбросим|удален\w*|удалил\w*|"
            r"свобод\w*|пуст\w*|нет|нету|без)\b",
            full_clean,
        )
        if not safe_icloud:
            return "Подозрение на блокировку iCloud (нет явного выхода/отвязки)"

    return None


def check_ban_markers(title, description="", phone_type="apple", model_id=None, ad_params=None):
    desc_no_seo = strip_seo_spam(description)
    t_title = clean_text(title)
    full = clean_text(f"{title} {desc_no_seo}")
    full_primary = strip_secondary_device_mentions(full)

    param_status, param_reason = check_ad_parameters_defects(ad_params)
    if param_status == "ban":
        return param_reason

    for pat in ACCESSORY_TITLE_PATTERNS:
        if re.search(pat, t_title):
            return f"Аксессуар в заголовке: {pat}"

    if STANDALONE_WATCH_OR_TABLET_TITLE_RE.search(t_title):
        return "Смарт-часы / планшет (не телефон)"

    if BUNDLE_WATCH_OR_TABLET_TITLE_RE.search(t_title):
        return "Мульти-лот: комплект со смарт-часами / планшетом"

    for pat in RENTAL_PATTERNS:
        if re.search(pat, full_primary):
            return f"Аренда/Прокат: {pat}"

    if re.search(BUY_INTENT_TITLE_START, t_title):
        return "Объявление о покупке (Куплю/Ищу в начале заголовка)"
    if not model_id and re.search(r"\b(?:куплю|ищу)\b", t_title):
        return "Объявление о покупке (Куплю/Ищу)"

    # Проверка конфликта модели заголовка и описания (подмена модели)
    if model_id:
        conflict = _detect_title_body_model_conflict(model_id, phone_type, desc_no_seo)
        if conflict:
            return conflict

    if CATASTROPHIC_DROP_RE.search(full_primary):
        return "Катастрофическое падение / повреждение корпуса"

    full_primary_stripped = HARMLESS_PHRASES_REGEX.sub(" ", full_primary)

    for m in DIRECT_DEAD_MARKERS:
        if _has_direct_marker_stripped(full_primary_stripped, m):
            return f"Прямой маркер брака: '{m}'"

    for m in NEGATABLE_DEAD_MARKERS:
        if _has_marker_without_negation_stripped(full_primary_stripped, m):
            return f"Маркер брака: '{m}'"

    for m in REPAIR_BAN_MARKERS:
        if _has_marker_without_negation_stripped(full_primary_stripped, m):
            return f"Маркер ремонта/копии: '{m}'"

    icloud_ban = _check_icloud_or_account_lock(full_primary)
    if icloud_ban:
        return icloud_ban

    if _has_marker_without_negation_stripped(full_primary_stripped, "заблокирован") or _has_marker_without_negation_stripped(full_primary_stripped, "на пароле"):
        return "Заблокирован / На пароле"

    if phone_type == "apple" and model_id in OLD_APPLE_100_BAT_MODELS:
        bat_val, bat_replaced, _, _ = extract_battery_info(full_primary, allow_standalone_pct=True)
        if bat_val == 100 and not bat_replaced:
            return f"Подозрительные 100% АКБ на {model_id} без указания замены банки"

    return None


# ================= 8. ЦВЕТ, КОРОБКА, ПАМЯТЬ И НОРМАЛИЗАЦИЯ МОДЕЛИ =================
def extract_color(title, description=""):
    discount_colors = [
        ("красный", r"\b(?:красн\w*|red|product\s*red)\b"),
        ("розовый", r"\b(?:розов\w*|pink)\b"),
        ("желтый", r"\b(?:желт\w*|yellow)\b"),
        ("коралловый", r"\b(?:кораллов\w*|coral)\b"),
    ]
    premium_colors = [
        ("черный", r"\b(?:черн\w*|black|midnight|темная\s+ночь|space\s*black)\b"),
        ("белый", r"\b(?:бел\w*|white|starlight|сияющая\s+звезда|silver|серебр\w*)\b"),
        ("графит", r"\b(?:графит\w*|graphite)\b"),
        ("синий", r"\b(?:син(?:ий|его|ем|яя|юю|им|ие)|голуб\w*|blue|sierra\s*blue)\b"),
        ("фиолетовый", r"\b(?:фиолетов\w*|purple|deep\s*purple)\b"),
        ("зеленый", r"\b(?:зелен\w*|green|alpine\s*green|мятн\w*)\b"),
        ("титан", r"\b(?:титан\w*|titanium)\b"),
        ("золотой", r"\b(?:золот\w*|gold)\b"),
    ]

    t_title = clean_text(title)
    for cname, pat in premium_colors:
        if re.search(pat, t_title):
            return cname, "standard"
    for cname, pat in discount_colors:
        if re.search(pat, t_title):
            return cname, "discount"

    t_desc = clean_text(strip_seo_spam(description))
    acc_color_re = re.compile(
        r"\b(?:красн\w*|розов\w*|желт\w*|кораллов\w*|red|pink|yellow|черн\w*|бел\w*|син\w*|голуб\w*|зелен\w*|фиолетов\w*)\s+"
        r"(?:чех\w*|кабел\w*|провод\w*|ремеш\w*|бампер\w*|накладк\w*|коробк\w*|пиксел\w*|точк\w*)\b"
        r"|\b(?:чех\w*|кабел\w*|провод\w*|ремеш\w*|бампер\w*|накладк\w*|коробк\w*)\s+"
        r"(?:красн\w*|розов\w*|желт\w*|кораллов\w*|red|pink|yellow|черн\w*|бел\w*|син\w*|голуб\w*|зелен\w*|фиолетов\w*)\b"
    )
    t_desc = acc_color_re.sub(" ", t_desc)

    for cname, pat in premium_colors:
        if re.search(pat, t_desc):
            return cname, "standard"
    for cname, pat in discount_colors:
        if re.search(pat, t_desc):
            return cname, "discount"

    return "не указан", "standard"


_OUT_OF_BOX_IDIOM_RE = re.compile(
    r"\bкак\s+из\s+коробк\w*\b"
    r"|\b(?:с|из)\s+коробк[ие]\s+(?:был\s+)?(?:в\s+|обклеен\w*|наклеен\w*|носил\w*|использовал\w*|под\s+|стоял\w*|стоит\b)"
    r"|\bкоробк\w*\s+только\s+от\s+\w+"
)


def detect_box_state(text):
    """
    Троичный признак коробки (совместим с sniper.py):
    0  = явно без коробки
    1  = явно есть коробка / полный комплект
    -1 = не указано
    """
    t = _OUT_OF_BOX_IDIOM_RE.sub(" ", clean_text(strip_seo_spam(text)))

    # ПРИОРИТЕТ 1: явное отрицание наличия коробки («коробки нету», «коробки уже нет», «отсутствует коробка»)
    no_box_patterns = [
        r"\b(?:нет|нету|без|отсутствует|отсутствуют)\s+(?:родн\w*\s+|оригинальн\w*\s+)?коробк[иауе]\b",
        r"\bкоробк[аиу]\s+(?:на\s+телефон\s+|от\s+телефона\s+)?(?:уже\s+|к\s+сожалению\s+|пока\s+|сейчас\s+)?"
        r"(?:нет|нету|отсутствует|не\s+сохранил\w*|утер[яе]н\w*|потерял\w*|потерян\w*|выбросил\w*|осталась\s+в\s+друг\w*)\b",
        r"\b(?:комплектация|комплект)\s+отсутствует\b",
        r"\bв\s+комплекте\s+только\s+(?:сам\s+)?(?:телефон|тело|смартфон|айфон|чехол\w*|провод|кабель|заряд\w*|блок|шнур)"
        r"(?:\s*(?:,|и|\+)\s*(?:сам\s+)?(?:телефон|чехол\w*|провод|кабель|заряд\w*|блок|шнур))*\b",
        r"\bтолько\s+(?:сам\s+)?(?:телефон|тушка|тело)\b(?!\s*(?:,|и|\+)\s*коробк)",
    ]
    for p in no_box_patterns:
        if re.search(p, t):
            return 0

    # ПРИОРИТЕТ 2: явное наличие коробки / полного комплекта
    yes_box_patterns = [
        r"\b(?:полн\w*|заводск\w*|весь)\s+комплект\w*\b",
        r"\bкомплект\s+как\s+(?:при\s+покупке|из\s+магазина|с\s+магазина)\b",
        r"\b(?:родн\w*|оригинальн\w*)\s+коробк\w*\b",
        r"\b(?:есть|имеется)\s+(?:родн\w*\s+|оригинальн\w*\s+)?коробк[аи]\b",
        r"\bкоробк[аи]\s+(?:и\s+[а-я]+\s+)?(?:имеется|есть|в\s+наличии|в\s+комплекте|на\s+месте|присутствует|сохранил\w*)\b",
        r"\b(?:в\s+комплекте|комплект|комплектация|из\s+допов|приданое|отдам)\b[^.!?\n]{0,60}\bкоробк[ауеи]\b",
        r"\bкоробк[ау]\s*(?:,|\+|\s+и\s+(?:провод|кабель|шнур|блок|заряд\w*|документ\w*|чек|чех\w*))",
        r"\b(?:с\s+коробк\w*|в\s+коробк\w*|коробк\w*\s+не\s+вскрывал\w*|запечатан\w*)\b",
    ]
    for p in yes_box_patterns:
        if re.search(p, t):
            return 1

    return -1


def extract_memory(title, description="", ad_params=None, valid_memories=None):
    if not valid_memories:
        valid_memories = [64, 128, 256, 512, 1024]
    sorted_mems = sorted(valid_memories, reverse=True)

    t_title = SMARTWATCH_SPAN_RE.sub(" ", clean_text(title))

    # 1. Явная память с ГБ/ТБ или RAM/ROM слэшем в заголовке имеет высший приоритет
    if 1024 in valid_memories and re.search(r"\b(?:1024|1\s*(?:tb|тб|терабайт\w*))\b", t_title):
        return 1024, False

    slash_title = re.search(r"\b(?:4|6|8|12|16)(?:\s*\+\s*\d{1,2})?\s*[/|]\s*(64|128|256|512|1024)\b", t_title)
    if slash_title and int(slash_title.group(1)) in valid_memories:
        return int(slash_title.group(1)), False

    rev_slash_title = re.search(r"\b(64|128|256|512|1024)\s*[/|]\s*(?:4|6|8|12|16)\b", t_title)
    if rev_slash_title and int(rev_slash_title.group(1)) in valid_memories:
        return int(rev_slash_title.group(1)), False

    for mem in sorted_mems:
        if re.search(rf"\b{mem}\s*(?:-\s*)?(?:гб|gb|гиг\w*|г\b|g\b)|\bна\s*{mem}\b", t_title):
            return mem, False

    # 2. Параметры объявления Куфара
    if ad_params:
        for p in ad_params:
            if p.get("p") in ("phablet_phones_memory", "mobile_phones_memory", "phones_memory", "memory"):
                val_str = str(p.get("vl") or p.get("v") or "")
                if "1 тб" in val_str.lower() or "1 tb" in val_str.lower() or "1024" in val_str:
                    if 1024 in valid_memories:
                        return 1024, False
                for mem in sorted_mems:
                    if re.search(rf"\b{mem}\b", val_str):
                        return mem, False

    # 3. Голое число памяти в заголовке (включая «iPhone 11/64» или «iPhone xr64» -> «iphone xr 64»)
    for mem in sorted_mems:
        pattern = rf"(?<!дом\s)(?<!кв\s)(?<!квартира\s)\b{mem}\b(?!\s*(?:р\b|руб|byn|дол|уе|\$|%|вт|w\b|дн|мп|mp|mah|мач|гц|hz|мм|mm))"
        if re.search(pattern, t_title):
            return mem, False

    # 4. Описание (без SEO-простыней и без вторичных устройств)
    t_desc = strip_secondary_device_mentions(SMARTWATCH_SPAN_RE.sub(" ", clean_text(strip_seo_spam(description))))

    if 1024 in valid_memories and re.search(r"\b(?:1024|1\s*(?:tb|тб|терабайт\w*))\b", t_desc):
        return 1024, False

    slash_desc = re.search(r"\b(?:4|6|8|12|16)(?:\s*\+\s*\d{1,2})?\s*[/|]\s*(64|128|256|512|1024)\b", t_desc)
    if slash_desc and int(slash_desc.group(1)) in valid_memories:
        return int(slash_desc.group(1)), False

    rev_slash_desc = re.search(r"\b(64|128|256|512|1024)\s*[/|]\s*(?:4|6|8|12|16)\b", t_desc)
    if rev_slash_desc and int(rev_slash_desc.group(1)) in valid_memories:
        return int(rev_slash_desc.group(1)), False

    for mem in sorted_mems:
        if re.search(rf"\b{mem}\s*(?:-\s*)?(?:гб|gb|гиг\w*|г\b|g\b)|\bна\s*{mem}\b", t_desc):
            return mem, False

    return valid_memories[0], True


def normalize_phone(title, description="", ad_params=None):
    desc_no_seo = strip_seo_spam(description)
    t_title = clean_text(title)
    t_body = clean_text(desc_no_seo)
    t_full = f"{t_title} {t_body}".strip()

    # Отсев чистых смарт-часов / планшетов и мульти-лотов «телефон + смарт-часы»
    if STANDALONE_WATCH_OR_TABLET_TITLE_RE.search(t_title):
        return None, "Смарт-часы / планшет (не телефон)"

    param_brand = ""
    param_model = ""
    if ad_params:
        for p in ad_params:
            pk = p.get("p")
            if pk in ("brand", "phones_brand", "mobile_phones_brand", "phablet_phones_brand"):
                param_brand = str(p.get("vl") or p.get("v") or "").lower().strip()
            elif pk in ("model", "phones_model", "mobile_phones_model", "phablet_phones_model"):
                param_model = str(p.get("vl") or p.get("v") or "").lower().strip()

    has_android_param = bool(
        param_brand and "apple" not in param_brand and any(b in param_brand for b in NON_APPLE_PARAM_BRANDS)
    )
    has_android_in_title = any(re.search(w, t_title) for w in ANDROID_BRAND_WORDS)
    has_android_in_body = any(re.search(w, strip_secondary_device_mentions(t_body)) for w in ANDROID_BRAND_WORDS)

    t_full_no_watch = SMARTWATCH_SPAN_RE.sub(" ", strip_secondary_device_mentions(t_full))
    has_strong_apple_cue = (
        bool(re.search(
            rf"\b(?:iphone|айфон|айф|apple|эпл|ios|айос|xs|хс|xr|хр|16{TIGHT_SEP}[eе]|"
            r"face\s*id|фейс\s*айди|фэйс\s*айди|true\s*tone|тру\s*тон|icloud|айклауд\w*|magsafe|магсейф)\b",
            t_full_no_watch,
        ))
        or ("apple" in param_brand)
    )
    has_soft_apple_cue = bool(
        re.search(rf"\b(?:pro{SEP}max|про{SEP}макс|promax|промакс|pro|про|mini|мини|se|се)\b", t_full_no_watch)
    )

    allow_apple_title = (
        not has_android_in_title
        and not has_android_param
        and (has_strong_apple_cue or (has_soft_apple_cue and not has_android_in_body))
    )
    allow_apple_body = (
        not has_android_in_title
        and not has_android_in_body
        and not has_android_param
        and (has_strong_apple_cue or has_soft_apple_cue)
    )

    clean_title_for_match = strip_secondary_device_mentions(t_title)
    found_in_title = _find_models_in_text(clean_title_for_match, allow_apple=allow_apple_title)

    # Проверка комплекта с часами/планшетом (например «iPhone 14 Pro + Apple Watch SE 2»)
    if BUNDLE_WATCH_OR_TABLET_TITLE_RE.search(t_title):
        if found_in_title:
            return None, f"Мульти-лот: {found_in_title[0][0]} + смарт-часы/планшет"
        return None, "Мульти-лот: комплект со смарт-часами/планшетом"

    if len(found_in_title) > 1:
        return None, f"Мульти-лот в заголовке: {', '.join(x[0] for x in found_in_title)}"

    # Доп. проверка скрытого мульти-лота в заголовке вида «11 и 11 про»
    if len(found_in_title) == 1 and re.search(r"\b(1[1-6])\s+(?:и|\+)\s+\1\s*(?:pro|про|max|макс|mini|мини|plus|плюс)\b", t_title):
        return None, "Мульти-лот в заголовке: несколько телефонов"

    if len(found_in_title) == 1:
        model_id, m_type, mem_list, query_str, _ = found_in_title[0]
        # Проверяем, не противоречит ли описание заголовку («IPhone 12» в заголовке, «Продам ухоженный iPhone 13» в тексте)
        conflict = _detect_title_body_model_conflict(model_id, m_type, desc_no_seo)
        if conflict:
            return None, conflict
        # И не продаётся ли в самом тексте комплект с часами («В комплекте отдаю наушники и часы» / «комплект ... и apple watch»)
        if re.search(r"\b(?:продаю\s+комплект|комплект\s*:?)[^.!?\n]{0,60}\b(?:apple\s+watch|galaxy\s+watch|смарт[\s\-]*час\w*)\b", t_body):
            return None, f"Мульти-лот: {model_id} + смарт-часы"
    else:
        # В заголовке не нашлось модели из Белого списка.
        # НЕ берём модель из body, если заголовок или параметры уже явно называют другой бренд/неподдерживаемую модель!
        if EXCLUSIVE_NON_WHITELIST_BRAND_RE.search(t_title):
            return None, "Модель не в Белом списке (сторонний бренд в заголовке)"
        if UNSUPPORTED_TITLE_MODEL_RE.search(t_title):
            return None, "Модель не в Белом списке (неподдерживаемая линейка в заголовке)"
        if param_brand and any(b in param_brand for b in ("honor", "huawei", "realme", "vivo", "oppo", "tecno", "infinix", "oneplus", "motorola", "nokia", "sony", "asus", "lenovo", "zte", "meizu", "nothing", "blackview", "doogee", "cubot", "itel")):
            return None, f"Модель не в Белом списке (бренд {param_brand})"

        clean_body_source = strip_secondary_device_mentions(t_body)
        found_in_body = _find_models_in_text(clean_body_source, allow_apple=allow_apple_body)

        # Защита от захвата Samsung S22..S25 / A54..A56 из случайных артикулов без слова Samsung в body
        if found_in_body and not re.search(r"\b(?:samsung|самсунг|galaxy)\b", t_full):
            found_in_body = [x for x in found_in_body if not x[0].startswith("Samsung ")]
        # Аналогично для Xiaomi 13T/14T без бренда в заголовке/теле
        if found_in_body and not re.search(r"\b(?:xiaomi|mi|ми|редми|redmi)\b", t_full):
            found_in_body = [x for x in found_in_body if not x[0].startswith("Xiaomi ")]

        if len(found_in_body) > 1:
            return None, f"Неоднозначная модель в описании / мульти-лот: {', '.join(x[0] for x in found_in_body[:3])}"
        elif len(found_in_body) == 1:
            model_id, m_type, mem_list, query_str, _ = found_in_body[0]
            # Если заголовок явно называет другой бренд (например Xiaomi/Redmi в заголовке, а в body Samsung) — блокируем
            if model_id.startswith("Samsung ") and re.search(r"\b(?:xiaomi|redmi|редми|poco|поко|pixel|пиксель)\b", t_title):
                return None, "Конфликт бренда заголовка и описания"
            if model_id.startswith(("Xiaomi ", "Redmi ", "Poco ")) and re.search(r"\b(?:samsung|самсунг|galaxy|pixel|пиксель)\b", t_title):
                return None, "Конфликт бренда заголовка и описания"
        else:
            # Фолбэк через параметр модели Куфара (только если он однозначно совпадает с Белым списком и не противоречит заголовку)
            if param_model and not UNSUPPORTED_TITLE_MODEL_RE.search(t_title):
                param_found = _find_models_in_text(clean_text(f"{param_brand} {param_model}"), allow_apple=("apple" in param_brand or allow_apple_title))
                if len(param_found) == 1:
                    model_id, m_type, mem_list, query_str, _ = param_found[0]
                else:
                    model_id = None
            else:
                model_id = None

            if not model_id:
                is_acc_or_rent = (
                    any(re.search(p, t_title) for p in ACCESSORY_TITLE_PATTERNS)
                    or any(re.search(p, t_full) for p in RENTAL_PATTERNS)
                )
                if HAS_RAPIDFUZZ and t_title.strip() and not is_acc_or_rent:
                    fuzz_title = re.sub(r"\b\d{1,2}\.\d{1,2}(?:\.\d{2,4})?\b", " ", SMARTWATCH_SPAN_RE.sub(" ", t_title))
                    choices = {m[0]: m for m in MODELS_WHITELIST if not (m[1] == "apple" and not allow_apple_title)}
                    if choices:
                        best = fuzz_process.extractOne(fuzz_title, list(choices.keys()), scorer=fuzz.token_set_ratio, score_cutoff=92)
                        if best:
                            cand_name = best[0].lower()
                            cand_nums = re.findall(r"\d+", cand_name)
                            title_nums = re.findall(r"\d+", fuzz_title)
                            if not all(n in title_nums for n in cand_nums):
                                return None, "Модель не в Белом списке (несовпадение поколения)"

                            suffix_words = [
                                ("pro", "про"), ("max", "макс"), ("plus", "плюс", "+"),
                                ("ultra", "ультра"), ("mini", "мини"), ("fe", "фе"), ("xl", "хл"),
                            ]
                            mismatch = False
                            for s_group in suffix_words:
                                in_cand = any(re.search(rf"\b{re.escape(s)}\b", cand_name) for s in s_group if s != "+")
                                in_title = any(re.search(rf"\b{re.escape(s)}\b", t_title) for s in s_group if s != "+") or ("+" in s_group and "+" in t_title)
                                if in_cand != in_title:
                                    mismatch = True
                                    break

                            if not mismatch:
                                for tight_s in (r"\d[eе]\b", r"\d[tт]\b", r"\d[aа]\b"):
                                    if bool(re.search(tight_s, cand_name)) != bool(re.search(tight_s, t_title)):
                                        mismatch = True
                                        break

                            if not mismatch:
                                model_id, m_type, mem_list, query_str = choices[best[0]][:4]
                            else:
                                return None, "Модель не в Белом списке (несовпадение модификации)"
                        else:
                            return None, "Модель не в Белом списке"
                    else:
                        return None, "Модель не в Белом списке"
                else:
                    return None, "Модель не в Белом списке"

    memory, is_assumed_mem = extract_memory(title, desc_no_seo, ad_params, mem_list)
    return {
        "model": model_id,
        "type": m_type,
        "memory": memory,
        "valid_memories": list(mem_list),
        "is_assumed_mem": bool(is_assumed_mem),
        "query": query_str,
        "key": f"{model_id}_{memory}GB",
    }, None


# ================= 9. ДЕТАЛЬНЫЕ ТЕГИ ДЕФЕКТОВ И CONDITION_GRADE =================
_SPEAKER_ISSUE_RE = re.compile(
    r"\b(?:тих\w*\s+(?:верхн\w*\s+|нижн\w*\s+|слухов\w*\s+)?динамик\w*|"
    r"динамик\w*\s+(?:немного\s+|чуть\s+|очень\s+|стал\w*\s+)?тих\w*|"
    r"хрип\w*\s+динамик\w*|динамик\w*\s+хрип\w*|"
    r"плохо\s+слышно|тихо\s+слышно|"
    r"проблем\w*\s+с\s+(?:микрофон\w*|динамик\w*|звук\w*)|"
    r"отошел\s+шлейф\s+микрофон\w*|тихий\s+микрофон)\b"
)

_CAMERA_ISSUE_RE = re.compile(
    r"\b(?:не\s+работает\s+(?:камер\w*|0[.,]5|ширик|широкоугольн\w*|портрет\w*|фокус\w*|вспышк\w*|фонарик)|"
    r"трясет\w*\s+камер\w*|камер\w*\s+трясет\w*|стучит\s+стабилизац\w*|жужжит\s+камер\w*|"
    r"пятн\w*\s+на\s+камер\w*|на\s+камер\w*\s+пятн\w*|пыль\s+под\s+(?:стекл\w*\s+)?камер\w*|"
    r"мутн\w*\s+камер\w*|камер\w*\s+мутн\w*|не\s+фокусиру\w*|"
    r"тресну\w*\s+стекл\w*\s+камер\w*|трещин\w*\s+на\s+(?:стекл\w*\s+)?камер\w*|разбит\w*\s+стекл\w*\s+камер\w*|"
    r"ошибк\w*\s+камер\w*)\b"
)

_PART_REPLACED_RE = re.compile(
    r"\b(?:менял\w*\s+(?:задн\w*\s+крышк\w*|задн\w*\s+стекл\w*|корпус|камер\w*|динамик\w*|шлейф|экран|дисплей)|"
    r"(?:задн\w*\s+крышк\w*|задн\w*\s+стекл\w*|корпус|камер\w*|экран|дисплей)\s+(?:был\w*\s+)?(?:менял\w*|заменен\w*|поменян\w*)|"
    r"замен\w*\s+(?:задн\w*\s+крышк\w*|задн\w*\s+стекл\w*|корпус\w*|камер\w*)|"
    r"вскрывал\w*|разбирал\w*|был\s+в\s+ремонте|делался\s+ремонт)\b"
)

_SCREEN_DEFECT_RE = re.compile(
    r"\b(?:черн\w*\s+пиксел\w*|бит\w*\s+пиксел\w*|выгоревш\w*\s+пиксел\w*|"
    r"нюанс[\s,:-]+пиксел\w*|пиксел\w*\s+на\s+экран\w*|пиксел\w*\s+не\s+разраста\w*|"
    r"дефф?ект\w*\s+на\s+(?:экран\w*|диспле\w*)|на\s+(?:экран\w*|диспле\w*)\s+(?:есть\s+)?(?:небольш\w*\s+|маленьк\w*\s+)?(?:дефф?ект\w*|нюанс\w*|пятн\w*|засвет\w*|полос\w*|черн\w*\s+точк\w*)|"
    r"черн\w*\s+точк\w*\s+на\s+(?:экран\w*|диспле\w*)|засвет\w*\s+на\s+(?:экран\w*|диспле\w*)|"
    r"ошибк\w*\s+(?:об\s+|о\s+)?(?:экран\w*|диспле\w*)|"
    r"(?:экран|дисплей)\s+(?:оригинал[\s,]+но\s+)?в\s+плохом\s+состоянии|"
    r"не\s+работает\s+(?:true\s*tone|тру\s*тон|трутон)|без\s+(?:true\s*tone|тру\s*тон\w*|трутон\w*))\b"
)

_SCREEN_WEAR_RE = re.compile(
    r"\b(?:царапин\w*|царапк\w*|потертост\w*)\s+(?:на|по)\s+(?:экран\w*|диспле\w*|стекл\w*)"
    r"|\bна\s+(?:экран\w*|диспле\w*)\s+(?:есть\s+|имеются\s+|присутствуют\s+)?(?:пару\s+|несколько\s+|мелк\w*\s+|небольш\w*\s+|глубок\w*\s+|множественн\w*\s+)?(?:царапин\w*|царапк\w*|потертост\w*)"
    r"|\bэкран\s+с\s+царап\w*"
)

_UNSPECIFIED_NUANCE_RE = re.compile(
    r"\b(?:дефф?ект\w*|нюанс\w*|косяк\w*|минус\w*)\s+(?:видн\w*\s+)?на\s+фото\w*"
    r"|\bиз\s+(?:минусов|нюансов|косяков)\s+(?:на\s+фото|см\s*фото)"
    r"|\bесть\s+(?:небольш\w*\s+|маленьк\w*\s+)?(?:дефф?ект\w*|нюанс\w*|косяк\w*)\b"
)

# Исключаем случай, когда продавец явно расшифровал «все нюансы (потертости из-за чехла) на фото»
_HARMLESS_CLARIFIED_NUANCE_RE = re.compile(
    r"\bвсе\s+нюансы\s*\(\s*(?:потертост\w*|следы)[^)]*\)\s*на\s+фото"
)

TRUE_DEFECT_TAGS = {
    "speaker_issue",
    "camera_issue",
    "screen_wear",
    "screen_defect",
    "body_heavy_wear",
    "part_replaced",
    "battery_replaced",
    "battery_service_or_unknown",
    "battery_low_lt75",
    "battery_low_75_79",
    "unspecified_nuance",
    "param_defect",
}

_STATED_OK_WORK_RE = re.compile(
    r"\b(?:все\s+(?:основные\s+)?функци\w*\s+(?:включая[^.!?\n]{0,40})?(?:работают|исправн\w*|в\s+порядке)|"
    r"работают\s+(?:абсолютно\s+)?все\s+функци\w*|"
    r"работает\s+(?:абсолютно\s+)?все\b|"
    r"работает\s+без\s+(?:каких[\s\-]*либо\s+)?(?:нарекани\w*|проблем|вопросов|ошибок)|"
    r"по\s+работе\s+(?:и\s+функционалу\s+)?(?:проблем\s+нет\w*|вопросов\s+нет\w*|без\s+(?:нарекани\w*|проблем|нюансов)|все\s+(?:отлично|исправно|четко|хорошо|супер|нормально))|"
    r"полная\s+работоспособност\w*|"
    r"технически\s+(?:телефон\s+)?(?:в\s+полном\s+порядке|полностью\s+исправен|исправен|без\s+проблем|10\s*(?:из|/)\s*10|идеал\w*)|"
    r"(?:face\s*id|фейс\s*айди|тру\s*тон|true\s*tone|touch\s*id|отпечаток\s+пальца)[^.!?\n]{0,40}\b(?:работает|работают|исправн\w*|рабоч\w*)|"
    r"экран[^.!?\n]{0,30}без\s+выгоран\w*|"
    r"нов\w*\s+запечатан\w*|запечатан\w*\s+не\s*активирован\w*)\b"
)


def extract_defect_tags(
    title,
    description="",
    phone_type="apple",
    battery_health=None,
    battery_replaced=False,
    battery_service_or_unknown=False,
    ad_params=None,
):
    desc_no_seo = strip_seo_spam(description)
    full_primary = strip_secondary_device_mentions(clean_text(f"{title} {desc_no_seo}"))
    full_primary_stripped = HARMLESS_PHRASES_REGEX.sub(" ", full_primary)
    tags = []

    def _add(tag):
        if tag not in tags:
            tags.append(tag)

    if _has_regex_without_negation_stripped(full_primary_stripped, _SPEAKER_ISSUE_RE):
        _add("speaker_issue")

    if _has_regex_without_negation_stripped(full_primary_stripped, _CAMERA_ISSUE_RE) or _has_marker_without_negation_stripped(full_primary_stripped, "менялась камера") or _has_marker_without_negation_stripped(full_primary_stripped, "камера менялась"):
        _add("camera_issue")

    if _has_regex_without_negation_stripped(full_primary_stripped, _PART_REPLACED_RE):
        _add("part_replaced")

    if _has_regex_without_negation_stripped(full_primary_stripped, _SCREEN_DEFECT_RE):
        _add("screen_defect")

    if _has_regex_without_negation_stripped(full_primary_stripped, _SCREEN_WEAR_RE):
        _add("screen_wear")

    # Тяжёлая косметика по корпусу (сколы, вмятины, коцки, трещинки/разбитие)
    body_heavy_markers = [m for m in HEAVY_COSMETIC_MARKERS if "экран" not in m] + [
        "трещинка", "трещина", "разбит", "разбита", "разбито", "битая крышка", "битый",
    ]
    if any(_has_marker_without_negation_stripped(full_primary_stripped, m) for m in body_heavy_markers) or CATASTROPHIC_DROP_RE.search(full_primary):
        _add("body_heavy_wear")

    # Лёгкая косметика («потертости от чехла», «следы эксплуатации») — информационный тег, не делает лот defective
    if any(_has_marker_without_negation_stripped(full_primary_stripped, m) for m in LIGHT_COSMETIC_MARKERS):
        _add("body_light_wear")

    if battery_replaced:
        _add("battery_replaced")
    if battery_service_or_unknown:
        _add("battery_service_or_unknown")

    if battery_health is not None and not battery_replaced:
        if battery_health < 75:
            _add("battery_low_lt75")
        elif battery_health < 80:
            _add("battery_low_75_79")
        elif battery_health < 85:
            _add("battery_80_84")
    elif battery_health is not None and battery_replaced and battery_health < 80:
        if battery_health < 75:
            _add("battery_low_lt75")
        else:
            _add("battery_low_75_79")

    param_status, _ = check_ad_parameters_defects(ad_params)
    if param_status == "defect":
        _add("param_defect")

    full_for_nuance = _HARMLESS_CLARIFIED_NUANCE_RE.sub(" ", full_primary)
    if _has_regex_without_negation(full_for_nuance, _UNSPECIFIED_NUANCE_RE):
        # Если конкретный дефект уже распознан, оставляем оба или добавляем unspecified_nuance для «дефекты на фото»
        if re.search(r"\b(?:дефф?ект\w*|нюанс\w*|косяк\w*)\s+(?:видн\w*\s+)?на\s+фото\w*", full_for_nuance) or not any(
            t in TRUE_DEFECT_TAGS for t in tags
        ):
            _add("unspecified_nuance")

    return tags


def parse_ad_condition(title, description="", ad_params=None):
    """
    Единый разбор объявления v4.0.4: модель, память, жёсткий бан, АКБ, коробка, цвет,
    теги дефектов и честная градация раскрытости состояния.
    """
    title = title or ""
    description = description or ""
    ad_params = ad_params or []

    phone_info, norm_error = normalize_phone(title, description, ad_params)

    if phone_info:
        model = phone_info["model"]
        memory = phone_info["memory"]
        is_assumed_mem = bool(phone_info["is_assumed_mem"])
        phone_type = phone_info["type"]
        key = phone_info["key"]
        query = phone_info["query"]
        valid_memories = list(phone_info["valid_memories"])
    else:
        model = None
        memory = None
        is_assumed_mem = False
        phone_type = None
        key = None
        query = None
        valid_memories = []

    desc_no_seo = strip_seo_spam(description)
    full_text = f"{title}\n{desc_no_seo}"
    t_full_clean = clean_text(full_text)

    effective_type = phone_type
    if effective_type is None:
        if any(re.search(w, t_full_clean) for w in ANDROID_BRAND_WORDS) and not re.search(r"\b(?:iphone|айфон|apple)\b", t_full_clean):
            effective_type = "android"
        elif re.search(r"\b(?:iphone|айфон|apple|ios|icloud|айклауд)\b", t_full_clean):
            effective_type = "apple"

    # Батарея извлекается для Apple (или если явно указан процент АКБ, не путая с мАч)
    allow_standalone_pct = (effective_type == "apple")
    bat_health, bat_replaced, bat_service, bat_note = extract_battery_info(
        full_text, allow_standalone_pct=allow_standalone_pct
    )
    if effective_type == "android" and bat_health is not None:
        # На Android оставляем battery_health только если в тексте было явное слово акб/аккумулятор/батарея с %
        if not re.search(r"\b(?:акб|аккумулятор\w*|батаре\w*|емкост\w*)[^\d.!?\n]{0,20}\b\d{2,3}\s*%", t_full_clean):
            bat_health = None

    ban_reason = check_ban_markers(
        title,
        description,
        phone_type=effective_type or "apple",
        model_id=model,
        ad_params=ad_params,
    )
    # Если normalize_phone выявил конфликт/подмену модели или мульти-лот с часами, фиксируем это и в ban_reason
    if ban_reason is None and norm_error and (
        norm_error.startswith("Конфликт модели")
        or norm_error.startswith("Конфликт бренда")
        or norm_error.startswith("Мульти-лот")
    ):
        ban_reason = norm_error

    box_raw = detect_box_state(full_text)
    has_box = box_raw if box_raw in (0, 1) else None

    color, color_tier = extract_color(title, description)

    defect_tags = extract_defect_tags(
        title,
        description,
        phone_type=effective_type or "apple",
        battery_health=bat_health,
        battery_replaced=bat_replaced,
        battery_service_or_unknown=bat_service,
        ad_params=ad_params,
    )

    has_defects = any(tag in TRUE_DEFECT_TAGS for tag in defect_tags)
    if ban_reason is not None and any(
        kw in ban_reason.lower()
        for kw in ("брак", "ремонт", "катастрофич", "блокировк", "заблокирован", "icloud", "apple id", "неисправн")
    ):
        has_defects = True

    if ban_reason is not None:
        condition_grade = "banned_or_parts"
    elif has_defects:
        condition_grade = "defective"
    else:
        has_good_native_bat = (bat_health is not None and bat_health >= 80 and not bat_replaced)
        desc_clean_only = strip_secondary_device_mentions(clean_text(desc_no_seo)).strip()
        has_explicit_working_details = bool(_STATED_OK_WORK_RE.search(t_full_clean)) and len(desc_clean_only) >= 25
        if has_good_native_bat or has_explicit_working_details:
            condition_grade = "used_stated_ok"
        else:
            condition_grade = "condition_unverified"

    return {
        "model": model,
        "memory": memory,
        "is_assumed_mem": is_assumed_mem,
        "phone_type": phone_type,
        "key": key,
        "query": query,
        "valid_memories": valid_memories,
        "norm_error": norm_error,
        "ban_reason": ban_reason,
        "battery_health": bat_health,
        "battery_replaced": bat_replaced,
        "battery_note": bat_note,
        "has_box": has_box,
        "color": color,
        "color_tier": color_tier,
        "defect_tags": defect_tags,
        "has_defects": has_defects,
        "condition_grade": condition_grade,
        "condition_label": CONDITION_GRADE_LABELS[condition_grade],
    }
