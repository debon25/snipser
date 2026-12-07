import unittest

import condition_parser as cp
from condition_parser import (
    CONDITION_GRADE_LABELS,
    check_ad_parameters_defects,
    check_ban_markers,
    clean_text,
    detect_box_state,
    extract_battery_health,
    extract_color,
    extract_memory,
    normalize_phone,
    parse_ad_condition,
)


class ConditionParserV404Tests(unittest.TestCase):
    # ================= 1. SEO-СПАМ, ПРОТИВОРЕЧИЯ, ЧАСЫ, ГОМОГЛИФЫ, СЛИТНАЯ ПАМЯТЬ =================
    def test_seo_spam_clouds_do_not_hijack_non_whitelisted_models(self):
        # Реальный кейс 1098699532: Honor x9a + облако тегов Samsung S22 / Xiaomi / iPhone
        seo_tail = (
            "\n.\n.\n.\n.\n.\n"
            "Apple iPhone / Samsung: Galaxy S20 / S21 / S22 / S22+ / S22 Ultra, S23 / S24 / S25, A54, A55, A56\n"
            "Xiaomi: Xiaomi 12 / 13 / 13T / 13T Pro / 14 / 14T\n"
            "Redmi: Note 12 / Note 13 / Note 13 Pro / Note 14\n"
        )
        res_honor = parse_ad_condition(
            "Honor x9a 6/128 +redmi buds",
            "Android, экран 6.67 AMOLED, память 128 ГБ, состояние хорошее." + seo_tail,
            [{"p": "phones_brand", "vl": "Honor"}, {"p": "phones_model", "vl": "X9a"}],
        )
        self.assertIsNone(res_honor["model"])
        self.assertIsNotNone(res_honor["norm_error"])

        # Реальный кейс 1099266556: Redmi A5 + SEO-облако с Xiaomi 13T / iPhone
        res_redmi_a5 = parse_ad_condition(
            "Redmi A5 6/64GB Доставка и Почта",
            "Состояние Нового! Комплект коробка зарядное +Бампер. ОЗУ 6|64 ГБ." + seo_tail,
            [{"p": "phones_brand", "vl": "Xiaomi"}, {"p": "phablet_phones_memory", "vl": "64 ГБ"}],
        )
        self.assertIsNone(res_redmi_a5["model"])
        self.assertIsNotNone(res_redmi_a5["norm_error"])

    def test_title_body_model_conflict_is_rejected_and_banned(self):
        # Реальный кейс 1099098549: заголовок iPhone 12, текст про iPhone 13
        res = parse_ad_condition(
            "IPhone 12 128gb",
            "Продам ухоженный iPhone 13 на 128 GB. Работает без нареканий. Замена аккумулятора на усиленный акб 88.",
            [{"p": "phones_brand", "vl": "Apple"}, {"p": "phones_model", "vl": "iPhone 12"}],
        )
        self.assertIsNone(res["model"])
        self.assertIsNotNone(res["ban_reason"])
        self.assertIn("Конфликт модели", res["ban_reason"])
        self.assertEqual(res["condition_grade"], "banned_or_parts")

        # Упоминание другой модели в контексте обмена НЕ должно считаться конфликтом
        res_exchange = parse_ad_condition(
            "iPhone 13 128gb",
            "Продам iPhone 13 128gb в отличном состоянии, батарея 89%. Возможен обмен на iPhone 15 Pro с моей доплатой.",
        )
        self.assertEqual(res_exchange["model"], "iPhone 13")
        self.assertIsNone(res_exchange["ban_reason"])
        self.assertEqual(res_exchange["condition_grade"], "used_stated_ok")

    def test_apple_watch_se2_bundle_is_not_iphone_se_2020_and_flagged_as_multilot(self):
        # Реальный кейс 1098932703: iPhone 14 Pro + Apple Watch SE 2
        res = parse_ad_condition(
            "iPhone 14 Pro + Apple Watch SE 2",
            "Продаю комплект iPhone 14 Pro 128 ГБ (Аккумулятор: 81%) и Apple Watch SE 2 поколения 40 мм (Аккумулятор: 75%).",
        )
        self.assertIsNone(res["model"])
        self.assertNotIn("iPhone SE 2020", res["norm_error"] or "")
        self.assertNotIn("iPhone SE 2020", res["ban_reason"] or "")
        self.assertIn("Мульти-лот", res["norm_error"] or "")
        self.assertEqual(res["condition_grade"], "banned_or_parts")
        # При этом АКБ часов (75%) не перебивает АКБ телефона (81%)
        self.assertEqual(res["battery_health"], 81)

        # Отдельные часы Apple Watch SE 2 не должны становиться iPhone SE 2020
        info_watch, err_watch = normalize_phone("Apple Watch SE 2 40mm", "В отличном состоянии")
        self.assertIsNone(info_watch)
        self.assertNotEqual(err_watch, "")

    def test_cyrillic_homoglyphs_and_tight_memory(self):
        # Реальный кейс 1099315685: іРhоnе SЕ 2020 (кириллические/украинские двойники букв)
        res_se = parse_ad_condition(
            "іРhоnе SЕ 2020",
            "Состояние хорошее, аккумулятор новый ёмкость 100% , никаких ошибок нет. Отпечаток пальца рабочий, трутон есть",
            [{"p": "phones_brand", "vl": "Apple"}, {"p": "phablet_phones_memory", "vl": "64 ГБ"}],
        )
        self.assertEqual(res_se["model"], "iPhone SE 2020")
        self.assertEqual(res_se["memory"], 64)
        self.assertFalse(res_se["is_assumed_mem"])
        self.assertEqual(res_se["battery_health"], 100)
        self.assertTrue(res_se["battery_replaced"])
        self.assertIsNone(res_se["ban_reason"])

        # Реальный кейс 1084986060: iPhone xr64 (слитное написание памяти)
        res_xr = parse_ad_condition(
            "iPhone xr64",
            "Продам в хорошем состоянии. Пользовались пару лет. Почтой не отправиляю",
        )
        self.assertEqual(res_xr["model"], "iPhone XR")
        self.assertEqual(res_xr["memory"], 64)
        self.assertFalse(res_xr["is_assumed_mem"])
        self.assertEqual(res_xr["condition_grade"], "condition_unverified")

    # ================= 2. АККУМУЛЯТОР =================
    def test_battery_keywords_orders_and_standalone_percent(self):
        # 1097317255: Аккумулятор - 76%
        self.assertEqual(extract_battery_health("iPhone 12 black 128гб\nАккумулятор - 76%"), 76)
        # 1099270893: 79% батареи
        self.assertEqual(extract_battery_health("iPhone 12, 128gb, 79% батареи, iOS 27"), 79)
        # 1097817040: акк 73%
        self.assertEqual(extract_battery_health("Состояние очень хорошее, царапин нет, акк 73%."), 73)
        # 1099147865: аккумулятор 73 держит хорошо (без знака %)
        self.assertEqual(extract_battery_health("не вскрывашка, аккумулятор 73 держит хорошо"), 73)
        # 1099286654: Аккумулятор:76%
        self.assertEqual(extract_battery_health("Face ID:работает\nАккумулятор:76%"), 76)
        # 1099126339 и 1099300019: отдельно стоящие 77 % / 80 % в заголовке iPhone
        self.assertEqual(extract_battery_health("iPhone 12 Mini 64 Gb 77 % Состояние хорошее"), 77)
        self.assertEqual(extract_battery_health("iPhone 12 Pro 128 Gb 80 % Состояние хорошее"), 80)

    def test_100_percent_original_does_not_shadow_real_80_percent_battery(self):
        # Реальный кейс 1099154992
        res = parse_ad_condition(
            "iPhone 12 128 ГБ фиолетовый",
            "• 100% оригинал, ни разу не разбирался, не падал и не был в ремонте.\n"
            "• Полная работоспособность, родной аккумулятор (максимальная ёмкость 80%).\n"
            "Комплект: родная коробка, без кабеля.",
        )
        self.assertEqual(res["battery_health"], 80)
        self.assertFalse(res["battery_replaced"])
        self.assertIsNone(res["ban_reason"])
        self.assertFalse(res["has_defects"])
        self.assertIn("battery_80_84", res["defect_tags"])
        self.assertEqual(res["condition_grade"], "used_stated_ok")

    def test_historical_battery_before_replacement_and_unknown_battery_state(self):
        # Реальный кейс 1099266777: «когда была батарея 78% поменял на новую»
        res_hist = parse_ad_condition(
            "iPhone 12 128 gb black",
            "iPhone 12 был в одних руках с 2022 года, когда была батарея 78% поменял на новую, все работает",
        )
        self.assertIsNone(res_hist["battery_health"])
        self.assertTrue(res_hist["battery_replaced"])
        self.assertIn("battery_replaced", res_hist["defect_tags"])
        self.assertTrue(res_hist["has_defects"])
        self.assertEqual(res_hist["condition_grade"], "defective")

        # Реальный кейс 1097669255: неоригинальная батарея, не видно состояние аккумулятора
        res_unk = parse_ad_condition(
            "iPhone 12 purple",
            "iPhone 12 128гб, имеет неоригинальную батарею, поэтому не видно состояние аккумулятора",
        )
        self.assertIsNone(res_unk["battery_health"])
        self.assertTrue(res_unk["battery_replaced"])
        self.assertIn("battery_replaced", res_unk["defect_tags"])
        self.assertIn("battery_service_or_unknown", res_unk["defect_tags"])
        self.assertTrue(res_unk["has_defects"])
        self.assertEqual(res_unk["condition_grade"], "defective")

    def test_honest_100_battery_replacement_on_old_iphones_is_not_banned(self):
        # 1097887443: акб 100% менялся на оригинал
        r1 = parse_ad_condition("Iphone 12 128gb 100%", "пару коцок по граням\nакб 100% менялся на оригинал\nВсе функции работают")
        self.assertIsNone(r1["ban_reason"])
        self.assertTrue(r1["battery_replaced"])
        self.assertEqual(r1["battery_health"], 100)
        self.assertEqual(r1["condition_grade"], "defective")

        # 1097899901: работает без нареканий, акб 100% менял на усиленную
        r2 = parse_ad_condition(
            "iPhone 12",
            "Продам айфон 12 , есть коробка , работает без нареканий, акб 100% менял на усиленную , в целом телефон в хорошем состоянии",
            [{"p": "phablet_phones_memory", "vl": "128 ГБ"}],
        )
        self.assertIsNone(r2["ban_reason"])
        self.assertTrue(r2["battery_replaced"])
        self.assertEqual(r2["has_box"], 1)

        # 1099123080: АКБ новый 100%
        r3 = parse_ad_condition("Айфон 11", "Айфон 11 на 128гб АКБ новый 100% всё как на фото!")
        self.assertIsNone(r3["ban_reason"])
        self.assertTrue(r3["battery_replaced"])

        # А подозрительные 100% без упоминания замены на старом iPhone 11 по-прежнему банятся
        r_fake = parse_ad_condition("iPhone 11 128gb", "Состояние идеал, родной акб 100%, не менялся!")
        self.assertIsNotNone(r_fake["ban_reason"])
        self.assertEqual(r_fake["condition_grade"], "banned_or_parts")

    # ================= 3. ДИНАМИК, КАМЕРА, ЭКРАН, ФЭЙС, КИРПИЧ, ПАДЕНИЯ, ОТРИЦАНИЕ НЕТУ =================
    def test_speaker_and_camera_defects(self):
        # 1099299225: Динамик немного тихий
        r_spk = parse_ad_condition("iPhone 12 128GB", "В хорошем состоянии. Рабочий. Динамик немного тихий, но не критично.")
        self.assertIn("speaker_issue", r_spk["defect_tags"])
        self.assertTrue(r_spk["has_defects"])
        self.assertEqual(r_spk["condition_grade"], "defective")

        # 1098044177: Менялась камера + скол на корпусе + комплект коробка
        r_cam = parse_ad_condition(
            "Iphone 13",
            "Обмен не предлагать\nКомплект: коробка, шнур, документы\nМенялась камера\nНебольшой скол на корпусе",
            [{"p": "phablet_phones_memory", "vl": "128 ГБ"}],
        )
        self.assertIn("camera_issue", r_cam["defect_tags"])
        self.assertIn("part_replaced", r_cam["defect_tags"])
        self.assertIn("body_heavy_wear", r_cam["defect_tags"])
        self.assertEqual(r_cam["has_box"], 1)
        self.assertTrue(r_cam["has_defects"])

        for cam_phrase in ("трясется камера", "пятно на камере", "мутная камера", "не фокусирует основная камера"):
            rc = parse_ad_condition("iPhone 13 128gb", cam_phrase)
            self.assertIn("camera_issue", rc["defect_tags"], msg=cam_phrase)
            self.assertTrue(rc["has_defects"], msg=cam_phrase)

    def test_screen_face_id_touch_pixels_and_scratches(self):
        # 1099286625: После падения перестал работать экран -> жёсткий бан
        r_dead_scr = parse_ad_condition("Redmi note 14", "После падения перестал работать экран. В комплекте телефон и коробка", [{"p": "phablet_phones_memory", "vl": "256 ГБ"}])
        self.assertIsNotNone(r_dead_scr["ban_reason"])
        self.assertEqual(r_dead_scr["condition_grade"], "banned_or_parts")

        # 1099300019: перестал работать Фэйс (через «э») + 80 % в заголовке
        r_face = parse_ad_condition(
            "iPhone 12 Pro 128 Gb 80 % Состояние хорошее",
            "Состояние хорошее, в оригинале и родне, в ремонт не носил, перестал работать Фэйс, заводской комплект",
        )
        self.assertIsNotNone(r_face["ban_reason"])
        self.assertEqual(r_face["battery_health"], 80)
        self.assertEqual(r_face["has_box"], 1)
        self.assertEqual(r_face["condition_grade"], "banned_or_parts")

        # 1099130147: иногда плохо реагирует экран -> жёсткий бан тача
        r_touch = parse_ad_condition("iPhone 12 Pro Max 128 gb", "Состояние хорошее, иногда плохо реагирует экран")
        self.assertIsNotNone(r_touch["ban_reason"])
        self.assertEqual(r_touch["condition_grade"], "banned_or_parts")

        # 1099149454, 1099297770, 1099075053: черный пиксель / нюанс, пиксель / деффект на экране
        for subj, body in (
            ("iPhone XS Max", "Продам айфон хс Макс, нету коробки, черный пиксель. Работает тру тон, работает фейс айди"),
            ("IPhone 13 128gb", "Отсутствует коробка\nНа экране есть небольшой нюанс, пиксель (на фото)\nСостояние аккумулятора 85%"),
            ("iPhone 13", "есть маленький деффект на экране, которому пол года, пиксели не разрастаются. Состояние батареи 75. Есть коробка."),
        ):
            rp = parse_ad_condition(subj, body)
            self.assertIsNone(rp["ban_reason"])
            self.assertIn("screen_defect", rp["defect_tags"])
            self.assertTrue(rp["has_defects"])
            self.assertEqual(rp["condition_grade"], "defective")

        # 1098953141: присутствуют царапины по экрану не критично ,коробки уже нет
        r_wear = parse_ad_condition(
            "Apple 11  128 gb",
            "Состояние достойное, полностью в оригинале без ремонтов и замен присутствуют царапины по экрану не критично ,коробки уже нет ,есть два бампера и кабель",
        )
        self.assertIn("screen_wear", r_wear["defect_tags"])
        self.assertTrue(r_wear["has_defects"])
        self.assertEqual(r_wear["has_box"], 0)
        self.assertEqual(r_wear["condition_grade"], "defective")

    def test_negation_netu_and_screen_error(self):
        # 1098644024: «Трещин нету», но «Горит только ошибка об экране, экран в плохом состоянии»
        r_err = parse_ad_condition(
            "iPhone 13 128GB",
            "Трещин нету, задняя крышка целая. Горит только ошибка об экране, и сам экран оригинал, но в плохом состоянии",
        )
        self.assertIsNone(r_err["ban_reason"])
        self.assertIn("screen_defect", r_err["defect_tags"])
        self.assertTrue(r_err["has_defects"])
        self.assertEqual(r_err["condition_grade"], "defective")

        # 1098068486: «дефектов по экрану и корпусу нету ... АКБ-86 процентов»
        r_ok = parse_ad_condition(
            "ФАСТ IPhone 13",
            "носился все время в чехле и в защитном стекле,дефектов по экрану и корпусу нету,не вскрывался,все детали оригинальные,ничего не менялось,АКБ-86 процентов,128 гигабайтов",
        )
        self.assertIsNone(r_ok["ban_reason"])
        self.assertFalse(r_ok["has_defects"])
        self.assertEqual(r_ok["battery_health"], 86)
        self.assertEqual(r_ok["memory"], 128)
        self.assertEqual(r_ok["condition_grade"], "used_stated_ok")

    def test_bricks_drops_cracks_replaced_back_and_photo_nuances(self):
        # 1099116436: режим восстановления / под запчасти / на восстановление
        r_rec = parse_ad_condition(
            "iphone 13 (описание)",
            "после обновления вошел в режим восстановления и не выходит\nпод запчасти(только целиком) либо на восстановление\nиз айклауда телефон вывел",
            [{"p": "phablet_phones_memory", "vl": "128 ГБ"}],
        )
        self.assertEqual(r_rec["condition_grade"], "banned_or_parts")

        # 1099084441: под восстановление / битый / пропадает яблоко
        r_boot = parse_ad_condition(
            "iPhone 15 Pro Max под восстановление",
            "Телефон битый с двух сторон, загорается и пропадает яблоко",
        )
        self.assertEqual(r_boot["condition_grade"], "banned_or_parts")

        # 1099269644: Нуждается в ремонте. ошибка при включении
        r_rep = parse_ad_condition("iPhone 15 Pro", "Нуждается в ремонте.ошибка при включении как на фото. АКБ 89%")
        self.assertEqual(r_rep["condition_grade"], "banned_or_parts")

        # 1099151061: Упал с 7 этажа в шахту лифта
        r_lift = parse_ad_condition("iPhone 14 Pro", "Упал с 7 этажа в шахту лифта")
        self.assertEqual(r_lift["condition_grade"], "banned_or_parts")

        # 1099157094: падение на плитку, результат на задней крышке
        r_tile = parse_ad_condition("IPhone 13 128 gb", "было падение на плитку, результат на задней крышке) ничего не менялось")
        self.assertTrue(r_tile["has_defects"])
        self.assertIn(r_tile["condition_grade"], ("banned_or_parts", "defective"))

        # 1097811928: трещинка на задней крышке
        r_crack = parse_ad_condition("Телефон iPhone 11 128гб", "Все функции работают, есть трещинка на задней крышке. Полный комплект: чехол, коробка, кабель")
        self.assertTrue(r_crack["has_defects"])
        self.assertEqual(r_crack["condition_grade"], "banned_or_parts")

        # 1099311076 и 1096781470: менялась задняя крышка
        r_back1 = parse_ad_condition("iPhone 11", "iPhone 11, 64 Гб. Аккумулятор 70%. Менялась задняя крышка. Отвязан от iCloud.")
        self.assertIn("part_replaced", r_back1["defect_tags"])
        self.assertIn("battery_low_lt75", r_back1["defect_tags"])
        self.assertEqual(r_back1["condition_grade"], "defective")

        r_back2 = parse_ad_condition("iphone 16 pro", "торг не большой,вскрывался,менялась задняя крышка , телефону 3 месяца ,полный комплект")
        self.assertIn("part_replaced", r_back2["defect_tags"])
        self.assertTrue(r_back2["has_defects"])
        self.assertEqual(r_back2["condition_grade"], "defective")

        # 1099296507 и 1098741679: дефекты видны на фото / нюансы на фото
        r_ph1 = parse_ad_condition("iPhone 11/64", "Состояние 8 из 10. Комплект: блок, кабель, чехол, коробка. Дефекты видны на фото")
        self.assertEqual(r_ph1["memory"], 64)
        self.assertEqual(r_ph1["has_box"], 1)
        self.assertIn("unspecified_nuance", r_ph1["defect_tags"])
        self.assertTrue(r_ph1["has_defects"])

        r_ph2 = parse_ad_condition("iphone 12 64 gb", "iphone 12 64 gb нюансы на фото")
        self.assertIn("unspecified_nuance", r_ph2["defect_tags"])
        self.assertTrue(r_ph2["has_defects"])

    # ================= 4. ICLOUD / APPLE ID И КОРОБКА =================
    def test_icloud_clean_signout_vs_locked_accounts(self):
        # 1098279878: Отвязали от iCloud
        r_clean1 = parse_ad_condition("Apple iPhone 12 ( 128 - GB, АКБ 79% )", "Отвязали от iCloud и сбросили все данные.")
        self.assertIsNone(r_clean1["ban_reason"])

        # 1098281895: С iCloud уже вышла
        r_clean2 = parse_ad_condition("IPHONE 12 на 128 гигабайт", "Не заблокирован и никаких ошибок нет. С iCloud уже вышла. Ёмкость аккумулятора 78-%.")
        self.assertIsNone(r_clean2["ban_reason"])
        self.assertEqual(r_clean2["battery_health"], 78)

        # Из iCloud вышел / отвязала от iCloud
        self.assertIsNone(check_ban_markers("iPhone 13 128gb", "Из iCloud вышел, полностью чистый"))
        self.assertIsNone(check_ban_markers("iPhone 13 128gb", "Отвязала от iCloud при покупке нового"))

        # 1097701095: надо менять дисплей и телефон на айклауда
        r_lock1 = parse_ad_condition("телефон айфон 12", "только надо менять дисплей и телефон на айклауда")
        self.assertIsNotNone(r_lock1["ban_reason"])
        self.assertIsNotNone(check_ban_markers("телефон айфон 12", "телефон на айклауда"))
        self.assertIsNotNone(check_ban_markers("телефон айфон 12", "висит на айклауде"))

        # 1097841518: Забыл пароль от апл айди / apple id / эпл айди
        for phrase in ("Забыл пароль от апл айди", "забыла пароль от Apple ID", "утерян пароль от эпл айди"):
            r_aid = parse_ad_condition("iphone 14 128gb", phrase)
            self.assertIsNotNone(r_aid["ban_reason"], msg=phrase)
            self.assertEqual(r_aid["condition_grade"], "banned_or_parts", msg=phrase)

        # 1099062362: Телефон взломали мошенники
        r_scam = parse_ad_condition("iPhone 15, Pink, 128 GB", "Телефон взломали мошенники, коробка и документы в наличии")
        self.assertIsNotNone(r_scam["ban_reason"])
        self.assertEqual(r_scam["has_box"], 1)
        self.assertEqual(r_scam["condition_grade"], "banned_or_parts")

    def test_box_detection_priority_and_strict_ternary_has_box(self):
        # 1099164470: «коробки нету ... зарядка не оригинал все в коробке, а она в брянской области» -> 0
        r_no1 = parse_ad_condition(
            "Айфон 13 128гб",
            "Состояние нового ,коробки нету, если прям надо то после нового года подвезу без проблем,зарядка не оригинал все в коробке , а она в брянской области",
        )
        self.assertEqual(r_no1["has_box"], 0)
        self.assertEqual(detect_box_state("коробки уже нет"), 0)

        # 1098011141 и 1089007647: «В комплекте: коробка, ...» -> 1
        r_yes1 = parse_ad_condition("IPHONE 12 128GB", "акб 79%\nВ комплекте: коробка, гарантийный талон, зарядное")
        self.assertEqual(r_yes1["has_box"], 1)

        r_yes2 = parse_ad_condition("Apple iPhone 12 128 Гб", "Емкость аккумулятора 85%\nВ комплекте: коробка, кабель и блок питания.")
        self.assertEqual(r_yes2["has_box"], 1)

        # Если про коробку ничего не сказано — СТРОГО None (никогда не превращать в 1!)
        r_none = parse_ad_condition("iPhone 13 128gb", "Хорошее состояние, без торга")
        self.assertIsNone(r_none["has_box"])
        self.assertEqual(detect_box_state("Хорошее состояние, без торга"), -1)

        # Идиома «как из коробки» без упоминания комплекта НЕ должна давать has_box=1
        r_idiom = parse_ad_condition("iPhone 13 128gb", "Внешне состояние как из коробки!")
        self.assertIsNone(r_idiom["has_box"])

    # ================= 5. ЧЕСТНОЕ РАЗДЕЛЕНИЕ CONDITION_GRADE =================
    def test_condition_grade_distinguishes_unverified_from_stated_ok(self):
        # Короткий/общий текст без АКБ и без раскрытия работы узлов -> condition_unverified
        r_unv = parse_ad_condition("Apple Iphone 13 128gb", "Хорошее состояние, без торга")
        self.assertEqual(r_unv["condition_grade"], "condition_unverified")
        self.assertEqual(r_unv["condition_label"], CONDITION_GRADE_LABELS["condition_unverified"])
        self.assertFalse(r_unv["has_defects"])
        self.assertIsNone(r_unv["ban_reason"])

        # Подробное описание с родным АКБ >= 80% и/или раскрытием работоспособности -> used_stated_ok
        r_ok = parse_ad_condition(
            "iPhone 13 128gb",
            "Телефон не вскрывался, родной аккумулятор 87%, Face ID и True Tone работают исправно, без дефектов.",
        )
        self.assertEqual(r_ok["condition_grade"], "used_stated_ok")
        self.assertEqual(r_ok["condition_label"], "дефекты не заявлены (требует осмотра)")

        # Проверка совместимости базовых функций модуля
        self.assertEqual(clean_text("Айфоша 13"), "iphone 13")
        self.assertEqual(extract_color("iPhone 13 Pink", ""), ("розовый", "discount"))
        self.assertEqual(extract_memory("Redmi Note 13 Pro 8+8/256", "", [], [128, 256, 512]), (256, False))
        self.assertEqual(check_ad_parameters_defects([{"p": "condition", "pl": "Состояние", "vl": "На запчасти"}])[0], "ban")


if __name__ == "__main__":
    unittest.main()
