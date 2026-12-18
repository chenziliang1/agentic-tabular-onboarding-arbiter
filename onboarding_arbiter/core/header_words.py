"""
Words of headers in German, Dutch, French, Italian, Spanish, Portuguese,
Japanese and Korean, which :mod:`.notation` reads besides English and
Chinese. Each table adds ways to write what notation already knows.

Accents do not matter: notation reads ``année`` and ``annee`` alike. A word
that is just as often something else is left out, or counts only where nothing
else is likely (``ALSO_WORDS``). Left out on purpose, among others: ``livre``
(also a book), ``real`` (also "actual"), ``pond`` and ``ons`` (Dutch 500 g and
100 g, and English words), ``zoll`` (also customs duty), ``miles`` alone
(Spanish thousands, English miles), ``mill`` and ``md``, ``ct``, ``sem``,
``seg``, ``ora`` and ``secondo``. ``ton`` stays the short ton, although Dutch
and Brazilian files mean a metric tonne by it: a field that declares tonnes is
asked about it rather than converted. Japanese and Korean weekdays in
brackets, such as ``(月)``, still read as a month.
"""

from __future__ import annotations

#: Units by kind, as in notation's table; new names for new units.
UNITS: dict[str, dict[str, str]] = {
    "weight": {
        "mg": "milligramm, milligramme, milligrammes, miligramo, miligramos, miligrama, miligramas",
        "g": "gramm, gramme, grammes, grammo, grammi, gramo, gramos, グラム, 그램",
        "kg": (
            "kilogramm, kilogramme, kilogrammes, chilogrammo, chilogrammi, kilogramo, "
            "kilogramos, quilo, quilos, quilograma, quilogramas, キログラム, 킬로그램, キロ, 킬로"
        ),
        "t": "tonnen, tonnellata, tonnellate, tonelada, toneladas, トン, 톤",
        "lb": "libra, libras, ポンド, 파운드",
        "oz": "onza, onzas, onca, oncas, オンス, 온스",
        "pfund": "pfund, pfd",  # 500 g in German, which no field declares
        "quintal": "quintaux, quintale, quintali",  # 100 kg, but not everywhere
    },
    "length": {
        "mm": "millimetro, millimetri, milimetro, milimetros, ミリメートル, 밀리미터",
        "cm": "zentimeter, centimetro, centimetri, centimetros, センチ, センチメートル, 센티, 센티미터",
        "m": "metri, metros, メートル, 미터",
        "km": (
            "chilometro, chilometri, kilometro, kilometros, quilometro, quilometros, "
            "キロメートル, 킬로미터"
        ),
        "in": "pouce, pouces, pollice, pollici, pulgada, pulgadas, polegada, polegadas, インチ, 인치",
        "ft": "フィート, 피트",
        "yd": "ヤード, 야드",
        "mi": "meile, meilen, mijl, mijlen, miglia, milla, millas, milha, milhas, マイル, 마일",
    },
    "area": {
        "sqm": (
            "qm, quadratmeter, vierkante meter, vierkante meters, metre carre, metres carres, "
            "mq, metro quadro, metri quadri, metro quadrato, metri quadrati, metro cuadrado, "
            "metros cuadrados, metro quadrado, metros quadrados, 平米, 제곱미터, 평방미터"
        ),
        "km2": "quadratkilometer, vierkante kilometer",
        "ha": "hektar, ettaro, ettari, hectarea, hectareas, ヘクタール, 헥타르",
        "tsubo": "坪, 평",
    },
    "volume": {
        "ml": "millilitro, millilitri, mililitro, mililitros, ミリリットル, 밀리리터",
        "cl": "zentiliter, centiliter, centilitre, centilitres, centilitro, centilitri",
        "l": "litro, litri, litros, リットル, 리터",
        "hl": "hl, hektoliter, hectoliter, hectolitre, hectolitres, ettolitro, ettolitri",
        "gal": "gallone, gallonen, galon, galones, galao, galoes, ガロン, 갤런",
        "m3": (
            "kbm, kubikmeter, kubieke meter, kubieke meters, metre cube, metres cubes, "
            "metro cubo, metri cubi, metro cubico, metros cubicos, 立米, 세제곱미터, 입방미터"
        ),
        "cm3": "ccm, kubikzentimeter",
    },
    "time": {
        "s": "sek, sekunde, sekunden, seconde, secondes, secondi, segundo, segundos, 초",
        "min": "mn, minuten, minuut, minuto, minuti, minutos, 분",  # mn: millions in money
        "h": (
            "stunde, stunden, uur, uren, heure, heures, ore, hora, horas, 時間, 시간"
        ),
        # German hours, or English "standard": it asks, unless the field
        # declares its hours as Std.
        "std": "std",
        "day": "tag, tage, tagen, dag, dagen, jour, jours, giorno, giorni, gg, dia, dias",
        "week": (
            "woche, wochen, weken, semaine, semaines, settimana, settimane, semana, semanas, 週"
        ),
        "month": (
            "monat, monate, monaten, maand, maanden, mois, mese, mesi, mes, meses, 개월, "
            "ヶ 月, ヵ 月, か 月, カ 月, ケ 月, 箇月"
        ),
        "year": "jahr, jahre, jahren, jaar, jaren, ans, annee, annees, anno, anni, ano, anos, 년",
    },
    "scale": {
        "k": (
            "tausend, duizend, millier, milliers, migliaia, mila, millar, millares, milhar, "
            "milhares, miles, miles de, 천"
        ),
        "m": (
            "millionen, mln, miljoen, miljoenen, milione, milioni, millon, millones, milhao, "
            "milhoes, 백만"
        ),
        "bn": (
            "mrd, mld, milliarde, milliarden, miljard, miljarden, milliard, milliards, miliardo, "
            "miliardi, mil millones, mil milhoes, bilhao, bilhoes, md, mds, 十億, 十亿, 십억"
        ),
        # 10^12 in German, Dutch, Spanish and European Portuguese; nobody declares it.
        "trillion": (
            "billionen, biljoen, biljoenen, billon, billones, biliao, bilioes, trilhao, trilhoes"
        ),
        "cent": "ct, cts, eurocent, eurocents, centime, centimes, centesimo, centesimi, centimo, centimos, centavo, centavos",
        "dozen": "dutzend, dozijn, douzaine, douzaines, dozzina, dozzine, docena, docenas, duzia, duzias",
        "万": "萬, 만",
        "十万": "십만",
        "千万": "천만",
        "亿": "億, 억",
    },
}

#: Ways to write currencies, to the codes they can stand for.
CURRENCIES: dict[str, str] = {
    "dollaro, dollari, dolar, dolares, ドル, 달러, 달러화": "USD CAD AUD NZD HKD SGD",
    (
        "amerikanischer dollar, amerikanische dollar, amerikaanse dollar, dollar us, "
        "dollars us, dollar americain, dollars americains, dollaro usa, dollari usa, "
        "dollaro americano, dollari americani, dolares americanos, dolares estadounidenses, "
        "dolares estadunidenses, 米 ドル, us ドル, 미국 달러, 미 달러, 미달러, us 달러"
    ): "USD",
    (
        "dollar canadien, dollars canadiens, dollaro canadese, dollari canadesi, "
        "dolares canadienses, dolares canadenses, カナダドル, 캐나다 달러"
    ): "CAD",
    "dolares australianos, 豪 ドル, 호주 달러": "AUD",
    "香港 ドル, 홍콩 달러": "HKD",
    "シンガポールドル, 싱가포르 달러": "SGD",
    "台湾 ドル, 대만 달러": "TWD",
    "ユーロ, 유로, 유로화": "EUR",
    (
        "pfund, pfund sterling, britisches pfund, britische pfund, pond sterling, brits pond, "
        "britse pond, livre sterling, livres sterling, sterlina, sterline, lira sterlina, "
        "lire sterline, libra, libras, libra esterlina, libras esterlinas, esterlinas, "
        "英 ポンド, ポンド, 파운드, 파운드화, 영국 파운드"
    ): "GBP",
    (
        "sfr, schweizer franken, zwitserse frank, zwitserse franken, franc suisse, "
        "francs suisses, franco svizzero, franchi svizzeri, francos suizos, francos suicos"
    ): "CHF",
    "danische krone, danische kronen, daenische kronen, deense kroon, deense kronen": "DKK",
    "schwedische krone, schwedische kronen, zweedse kroon, zweedse kronen": "SEK",
    "norwegische krone, norwegische kronen, noorse kroon, noorse kronen": "NOK",
    "yenes, ienes, 日本円, 엔, 엔화, 일본 엔": "JPY",
    "yuanes, 人民元, 위안, 위안화, 중국 위안": "CNY",
    "ウォン, 원, 원화": "KRW",
    "reais": "BRL",
    "pesos": "MXN ARS CLP COP UYU DOP PHP",
    "pesos mexicanos": "MXN",
    "pesos argentinos": "ARS",
    "pesos chilenos": "CLP",
    "pesos colombianos": "COP",
    "pesos uruguayos": "UYU",
}

#: Scales that are also other words: they count beside a currency, alone in
#: their brackets or after "in". ``mila`` is also a name.
SHORT_SCALES = frozenset({"mila", "md", "mds"})
#: Scales that are something else where no money is involved: Spanish
#: ``miles`` are thousands, English ones are a distance.
OTHER_THAN_MONEY = frozenset({"miles", "md", "mds"})  # md: also man-days
#: Scales that count only for money: ``Pallet Ct`` is a count.
MONEY_ONLY = frozenset({"ct", "cts"})
#: Scales that count only in brackets: ``Miles Driven`` is a distance.
IN_BRACKETS = frozenset({"ct", "cts", "miles"})
#: Units with two meanings: asked about even beside another unit of their kind.
TWO_MEANINGS = frozenset({"std"})
#: Words for "per": what follows says what it is divided by.
PER = frozenset({"per", "pro", "je", "par", "por"})
#: Japanese and Korean put "per" after what it divides by: ``kg当たり``.
PER_AFTER = frozenset({"当たり", "当り", "あたり", "당"})
#: Korean counts that 당 is joined to: ``개당`` is per piece.
KOREAN_COUNTS = ("개", "명", "인", "건", "회")
#: What a "/" divides by, besides notation's own: ``€/Tag``, ``R$/peça``.
PER_WHAT = frozenset(
    "tag dag jour j giorno gg dia semana semaine settimana woche mes mois mese monat "
    "maand ano anno an jahr jaar hora heure stunde uur unidad unidade unite ud uds stk "
    "stuck stuks piece pce pezzo pz pieza peca persona personne pessoa person "
    "일 월 년 주 명 개 週 個 名 回 泊".split()
)
#: Words for "in": ``Durée en jours``, ``Valor em reais``.
IN = frozenset({"in", "en", "em"})
#: Words that may stand beside a unit in its brackets.
FILLERS = frozenset(
    "en em de da do di del netto brutto bruto ca circa inkl exkl zzgl incl excl einheit "
    "eenheid gesamt totaal brut ht ttc env environ lordo neto neta liquido aprox unidad "
    "unidade unite 単位 税込 税込み 税抜 税抜き 税別 約 合計 단위 약 총 합계 부가세 기준 환산".split()
)
#: Outside brackets these say which period is meant, not the unit.
PERIODS = frozenset(
    "tag tage tagen dag dagen jour jours giorno giorni gg dia dias woche wochen weken "
    "semaine semaines settimana settimane semana semanas monat monate monaten maand "
    "maanden mois mese mesi mes meses jahr jahre jahren jaar jaren ans annee annees anno "
    "anni ano anos 時間 시간 週".split()
)
#: Units that are also ordinary words: outside brackets they count at the end.
ALSO_WORDS = frozenset(
    "std ore hora segundo seconde secondes secondi metri pouce pouces pollice pollici "
    "キロ 킬로 トン 톤 평 坪".split()
)
#: Words for a percentage.
PERCENT = frozenset(
    "prozent procent pourcentage pourcent percentuale porcentaje porcentagem percentual "
    "パーセント 퍼센트".split()
)
#: Words that are a currency as well as a weight.
POUNDS = ("pound", "pfund", "libra", "ポンド", "파운드")
#: Korean scales joined to a currency in one word: 천원, 백만달러.
KOREAN_SCALES = ("십억", "천만", "백만", "십만", "억", "천", "만")
KOREAN_CURRENCIES = (
    "원화",
    "원",
    "달러화",
    "달러",
    "엔화",
    "엔",
    "유로화",
    "유로",
    "위안화",
    "위안",
)
#: Currencies of one Korean syllable. Outside brackets they count only as the
#: last word: ``원 금액`` is the original amount. In brackets they count unless
#: a word for a price or amount follows: ``(원/kg)``, ``(원 VAT 별도)``.
SHORT_CURRENCIES = frozenset({"원", "엔"})
#: After these 원 means "original": ``(원 가격)``, ``(원 통화)``. Before any
#: other word it is asked about as the won: ``(원 VAT 별도)``, ``(원 톤당)``.
ORIGINAL_WHAT = frozenset(
    "가격 통화 단가 금액 값 화폐 가 액 데이터 자료 출처 파일 문서 시트 계약 계약서 견적 수치 표기 "
    "currency price prices amount amounts value values source data".split()
)
