"""
Headers in other languages: what the header reader makes of them under a few
kinds of field. Each row: the field, the header, and the outcome, which is
``none``, ``unit:<the declared unit applied>`` or ``conflict:<the question>``.
"""

import pytest

from onboarding_arbiter.core import notation
from onboarding_arbiter.core.parsers import FloatParser

FIELDS = {
    "MONEY": FloatParser(currency_symbols=("$", "USD")),
    "EURO": FloatParser(currency_symbols=("€", "EUR")),
    "WEIGHT": FloatParser(units={"kg": 1, "t": 1000, "lb": 0.45359237}),
    "HOURS": FloatParser(units={"h": 1, "min": 1 / 60}),
    "PLAIN": FloatParser(),
}


def outcome(field: str, header: str) -> str:
    parser = FIELDS[field]
    stated = notation._find_stated(parser, header)
    foreign = notation._foreign(
        stated.currencies, notation._accepted_currencies(parser)
    )
    if foreign:
        return "conflict:in " + " or ".join(sorted(foreign))
    if len({parser.units[unit] for unit in stated.units}) > 1:
        return "conflict:in " + " or ".join(stated.units)
    if stated.foreign:
        return f"conflict:in {stated.foreign[0]!r}"
    if stated.units:
        return "unit:" + ",".join(stated.units)
    return "none"


HEADERS = [
    ("EURO", "Umsatz (TEUR)", "conflict:in 'thousand'"),  # German
    ("EURO", "Umsatz in Tsd. €", "conflict:in 'tsd'"),  # German
    ("EURO", "Umsatz (T€)", "conflict:in 'thousand'"),  # German
    ("EURO", "Umsatz (Mio. €)", "conflict:in 'mio'"),  # German
    ("EURO", "Omzet (mln euro)", "conflict:in 'mln'"),  # Dutch
    ("EURO", "Investitionen (Mrd. EUR)", "conflict:in 'mrd'"),  # German
    ("EURO", "Omzet (x € 1.000)", "conflict:in '000'"),  # Dutch
    ("EURO", "Arbeitspreis (ct/kWh)", "conflict:in 'ct'"),  # German
    ("EURO", "Betrag (sFr.)", "conflict:in CHF"),  # German
    ("EURO", "Betrag (Pfund)", "conflict:in GBP"),  # German
    ("MONEY", "Rechnungsbetrag in Euro", "conflict:in EUR"),  # German
    ("WEIGHT", "Gewicht (Tonnen)", "unit:t"),  # German
    ("WEIGHT", "Leergewicht pro Palette (kg)", "unit:kg"),  # German
    ("WEIGHT", "Gewicht (Pfund)", "conflict:in 'pfund'"),  # German
    ("WEIGHT", "Laadgewicht (ton)", "conflict:in 'ton'"),  # Dutch
    ("HOURS", "Arbeitszeit (Std.)", "conflict:in 'std'"),  # German
    ("HOURS", "Gewerkte uren", "unit:h"),  # Dutch
    ("HOURS", "Rijtijd (minuten)", "unit:min"),  # Dutch
    ("HOURS", "Stunden/Woche", "unit:h"),  # German
    ("HOURS", "Verlof (dagen)", "conflict:in 'dagen'"),  # Dutch
    ("EURO", "Zoll (EUR)", "none"),  # German
    ("EURO", "Preis pro Pfund (EUR)", "none"),  # German
    ("EURO", "Mietpreis je qm (EUR)", "none"),  # German
    ("EURO", "Kaltmiete (€/Monat)", "none"),  # German
    ("EURO", "Huur per maand (€)", "none"),  # Dutch
    ("EURO", "Omzet dit jaar (€)", "none"),  # Dutch
    ("EURO", "Bedrag incl. btw (€)", "none"),  # Dutch
    ("EURO", "Pfandbetrag (EUR)", "none"),  # German
    ("EURO", "Fracht (EUR/t)", "none"),  # German
    ("EURO", "Std.-Lohn (€)", "none"),  # German
    ("EURO", "Umsatz KW 12 (€)", "none"),  # German
    ("MONEY", "Betrag (US-Dollar)", "none"),  # German
    ("HOURS", "Min. Arbeitszeit", "none"),  # German
    ("HOURS", "Dienstplan Tag", "none"),  # German
    ("HOURS", "Std. Abweichung", "none"),  # German
    ("PLAIN", "Menge (Stk.)", "none"),  # German
    ("PLAIN", "Ons kenmerk", "none"),  # Dutch
    ("PLAIN", "Aantal colli per pallet", "none"),  # Dutch
    ("PLAIN", "Colli (st.)", "none"),  # Dutch
    ("WEIGHT", "Gewicht ca.", "none"),  # German
    ("EURO", "Montant TTC (€)", "none"),  # French
    ("EURO", "Prix unitaire HT", "none"),  # French
    ("EURO", "Chiffre d'affaires du mois", "none"),  # French
    ("EURO", "Loyer au m² (€)", "none"),  # French
    ("EURO", "Livraison franco de port", "none"),  # French
    ("PLAIN", "Livres vendus", "none"),  # French
    ("PLAIN", "Ancienneté (ans)", "none"),  # French
    ("MONEY", "Prix en dollars américains", "none"),  # French
    ("PLAIN", "Taux (pour cent)", "none"),  # French
    ("HOURS", "Nombre de jours", "none"),  # French
    ("EURO", "Loyer (€ HT/mois)", "none"),  # French
    ("EURO", "Importo IVA inclusa", "none"),  # Italian
    ("EURO", "Prezzo al pezzo (€)", "none"),  # Italian
    ("EURO", "Resa franco fabbrica", "none"),  # Italian
    ("HOURS", "Ore lavorate", "none"),  # Italian
    ("HOURS", "Ora inizio turno", "none"),  # Italian
    ("WEIGHT", "Peso secondo bolla", "none"),  # Italian
    ("PLAIN", "Superficie (mq)", "none"),  # Italian
    ("MONEY", "Prezzo (dollari USA)", "none"),  # Italian
    ("PLAIN", "Anni di servizio", "none"),  # Italian
    ("WEIGHT", "Poids brut (kg)", "unit:kg"),  # French
    ("WEIGHT", "Poids net en tonnes", "unit:t"),  # French
    ("HOURS", "Heures/jour", "unit:h"),  # French
    ("HOURS", "Temps de pause (mn)", "unit:min"),  # French
    ("HOURS", "Délai de livraison (jours)", "conflict:in 'jours'"),  # French
    ("MONEY", "Montant (€)", "conflict:in EUR"),  # French
    ("EURO", "CA HT (K€)", "conflict:in 'k'"),  # French
    ("EURO", "Budget (en milliers d'euros)", "conflict:in 'milliers'"),  # French
    ("EURO", "Investissements (Mds €)", "conflict:in 'mds'"),  # French
    ("EURO", "Salaire (dollars canadiens)", "conflict:in CAD"),  # French
    ("WEIGHT", "Poids (quintaux)", "conflict:in 'quintaux'"),  # French
    ("EURO", "Fatturato (migliaia di €)", "conflict:in 'migliaia'"),  # Italian
    ("EURO", "Ricavi (mln €)", "conflict:in 'mln'"),  # Italian
    ("EURO", "Importo (€/000)", "conflict:in '000'"),  # Italian
    ("MONEY", "Costo (franchi svizzeri)", "conflict:in CHF"),  # Italian
    ("WEIGHT", "Peso (tonnellate)", "unit:t"),  # Italian
    ("WEIGHT", "Peso (ton.)", "conflict:in 'ton'"),  # Italian
    ("HOURS", "Durata (ore)", "unit:h"),  # Italian
    ("HOURS", "Totale ore", "unit:h"),  # Italian
    ("HOURS", "Ferie (gg)", "conflict:in 'gg'"),  # Italian
    ("EURO", "Importe neto (€)", "none"),  # es
    ("EURO", "Base imponible", "none"),  # es
    ("EURO", "IVA (%)", "none"),  # es
    ("EURO", "Precio unitario (€/ud.)", "none"),  # es
    ("EURO", "Alquiler mensual (€/mes)", "none"),  # es
    ("EURO", "Renta por m² (€)", "none"),  # es
    ("EURO", "Ingresos este año", "none"),  # es
    ("EURO", "Coste por kg (€)", "none"),  # es
    ("EURO", "Tarifa (€/hora)", "none"),  # es
    ("MONEY", "Precio por día (USD)", "none"),  # es
    ("MONEY", "Valor em dólares", "none"),  # pt-BR
    ("MONEY", "Salário bruto mensal", "none"),  # pt-BR
    ("WEIGHT", "Peso líquido", "none"),  # pt-PT
    ("WEIGHT", "Pesos brutos", "none"),  # es
    ("WEIGHT", "Peso por caja", "none"),  # es
    ("HOURS", "Hora de entrada", "none"),  # es
    ("HOURS", "Segundo turno", "none"),  # pt-BR
    ("PLAIN", "Distancia recorrida (millas)", "none"),  # es
    ("PLAIN", "Nº de empleados", "none"),  # es
    ("PLAIN", "Vendas ano anterior", "none"),  # pt-PT
    ("EURO", "Importe (miles de €)", "conflict:in 'miles de'"),  # es
    ("PLAIN", "Unidades (milhares)", "conflict:in 'milhares'"),  # pt-BR
    ("EURO", "Ventas (millones de euros)", "conflict:in 'millones'"),  # es
    ("EURO", "Valor (mil €)", "conflict:in 'mil'"),  # pt-PT
    ("EURO", "Valor (mil milhões €)", "conflict:in 'mil milhoes'"),  # pt-PT
    ("MONEY", "Receita (R$ mil)", "conflict:in BRL"),  # pt-BR
    ("MONEY", "Valor em reais", "conflict:in BRL"),  # pt-BR
    (
        "MONEY",
        "Monto (pesos)",
        "conflict:in ARS or CLP or COP or DOP or MXN or PHP or UYU",
    ),  # es
    ("MONEY", "Total (US$ MM)", "conflict:in 'mm'"),  # es
    ("EURO", "Precio (libras)", "conflict:in GBP"),  # es
    ("EURO", "Base imponible (céntimos)", "conflict:in 'centimos'"),  # es
    ("WEIGHT", "Peso (toneladas)", "unit:t"),  # es
    ("WEIGHT", "Peso em quilos", "unit:kg"),  # pt-BR
    ("WEIGHT", "Peso neto (libras)", "unit:lb"),  # es
    ("WEIGHT", "Peso (miles de kg)", "conflict:in 'miles de'"),  # es
    ("HOURS", "Duração (minutos)", "unit:min"),  # pt-BR
    ("HOURS", "Horas/día", "unit:h"),  # es
    ("HOURS", "Duración (días)", "conflict:in 'dias'"),  # es
    ("PLAIN", "請求書番号", "none"),  # ja
    ("MONEY", "合計金額（税込）", "none"),  # ja
    ("MONEY", "月額賃料", "none"),  # ja
    ("HOURS", "勤務時間", "none"),  # ja
    ("HOURS", "残業時間", "none"),  # ja
    ("MONEY", "1人当たり売上", "none"),  # ja
    ("MONEY", "米国売上", "none"),  # ja
    ("MONEY", "人月単価", "none"),  # ja
    ("PLAIN", "年齢(才)", "none"),  # ja
    ("PLAIN", "床面積(坪)", "none"),  # ja
    ("WEIGHT", "kg当たり単価(ドル)", "none"),  # ja
    ("PLAIN", "판매수량", "none"),  # ko
    ("MONEY", "공급가액", "none"),  # ko
    ("PLAIN", "인원", "none"),  # ko
    ("HOURS", "근무 시간", "none"),  # ko
    ("HOURS", "시작 시간", "none"),  # ko
    ("MONEY", "1인당 매출", "none"),  # ko
    ("HOURS", "근무시간(월)", "none"),  # ko
    ("MONEY", "원금액", "none"),  # ko
    ("MONEY", "金額(円)", "conflict:in JPY"),  # ja
    ("EURO", "売上高（百万円）", "conflict:in JPY"),  # ja
    ("MONEY", "金額(千ドル)", "conflict:in '千'"),  # ja
    ("EURO", "金額(米ドル)", "conflict:in USD"),  # ja
    ("WEIGHT", "重量(キロ)", "unit:kg"),  # ja
    ("WEIGHT", "重量(グラム)", "conflict:in 'グラム'"),  # ja
    ("HOURS", "残業時間（時間）", "unit:h"),  # ja
    ("HOURS", "契約期間(ヶ月)", "conflict:in 'ヶ 月'"),  # ja
    ("PLAIN", "数量(千個)", "conflict:in '千'"),  # ja
    ("PLAIN", "売上(億円)", "conflict:in '億'"),  # ja
    ("MONEY", "금액(원)", "conflict:in KRW"),  # ko
    ("EURO", "매출액(단위: 백만원)", "conflict:in KRW"),  # ko
    ("MONEY", "금액(천 달러)", "conflict:in '천'"),  # ko
    ("WEIGHT", "중량(톤)", "unit:t"),  # ko
    ("WEIGHT", "중량(파운드)", "unit:lb"),  # ko
    ("HOURS", "근무시간(시간)", "unit:h"),  # ko
    ("HOURS", "소요시간(분)", "unit:min"),  # ko
    ("PLAIN", "매출(억원)", "conflict:in '억'"),  # ko
    ("MONEY", "연봉(만원)", "conflict:in KRW"),  # ko
    ("MONEY", "금액(엔)", "conflict:in JPY"),  # ko
    # Words that are something else as well, in English or elsewhere.
    ("HOURS", "Cycle Time (Std)", "conflict:in 'std'"),  # English: standard
    ("EURO", "Umsatz Mio", "conflict:in 'mio'"),  # German
    ("MONEY", "단가(원/kg)", "conflict:in KRW"),  # Korean
    ("MONEY", "금액(원, VAT 포함)", "conflict:in KRW"),  # Korean
    ("MONEY", "매출 (단위: 원, 부가세 포함)", "conflict:in KRW"),  # Korean
    ("MONEY", "단가(엔/kg)", "conflict:in JPY"),  # Korean
    ("MONEY", "원 금액", "none"),  # Korean: the original amount
    ("MONEY", "금액 (공급가 원 기준)", "conflict:in KRW"),  # Korean
    ("MONEY", "금액(공급가 원, 부가세 별도)", "conflict:in KRW"),  # Korean
    ("MONEY", "가격 (원 환산)", "conflict:in KRW"),  # Korean: converted to won
    ("MONEY", "정가 (원 가격)", "none"),  # Korean: the original price
    ("MONEY", "금액 (원 통화)", "none"),  # Korean: the original currency
    ("MONEY", "단가 (원 단가)", "none"),  # Korean
    ("MONEY", "금액 (원 금액)", "none"),  # Korean
    ("MONEY", "Amount (원 currency)", "none"),  # Korean
    ("HOURS", "Dauer (Std/Min)", "conflict:in 'std'"),  # German
    ("HOURS", "Pause (Min/Std)", "conflict:in 'std'"),  # German
    ("HOURS", "Arbeitszeit Std/Min", "conflict:in 'std'"),  # German
    ("HOURS", "Cycle Time Std (min)", "conflict:in 'std'"),  # English
    ("MONEY", "価格(1000g当たり)", "none"),  # Japanese: per 1000 g
    ("MONEY", "Price per Carat ($/ct)", "none"),  # English
    ("MONEY", "Freight ($ / 100 miles)", "none"),  # English
    ("MONEY", "Pallet Ct", "none"),  # English
    ("MONEY", "Item Ct", "none"),  # English
    ("MONEY", "Miles Driven", "none"),  # English
    ("MONEY", "Paper Mill Revenue", "none"),  # English
    ("MONEY", "Asset Tag", "none"),  # English
    ("MONEY", "Par Value (USD)", "none"),  # English
    ("MONEY", "Pro Forma Total (USD)", "none"),  # English
    ("MONEY", "Std Cost", "none"),  # English
    ("MONEY", "Mila Store Sales", "none"),  # English
    ("PLAIN", "Margin (per cent)", "none"),  # English
    ("PLAIN", "Charge (MD)", "none"),  # English
    ("PLAIN", "Distance (miles)", "none"),  # English
    ("EURO", "Umsatz (T€)", "conflict:in 'thousand'"),  # German
    ("HOURS", "Durée (année)", "conflict:in 'annee'"),  # French
    ("HOURS", "Duree (annee)", "conflict:in 'annee'"),  # French
]

#: Left out on purpose: "Mill." is also a factory, "Tm" a trademark, and in
#: Japanese and Korean shift sheets "(月)" is Monday, not a month.
NOT_READ = [
    ("EURO", "Facturación (Mill. €)", "none"),  # es
    ("WEIGHT", "Peso (Tm)", "none"),  # es
    ("HOURS", "勤務時間(月)", "conflict:in '月'"),  # ja
]


@pytest.mark.parametrize(("field", "header", "expected"), HEADERS + NOT_READ)
def test_header(field: str, header: str, expected: str):
    assert outcome(field, header) == expected


def test_a_count_before_per_is_not_a_scale():
    parser = FloatParser(
        currency_symbols=("¥", "JPY", "円"), units={"千": 1000, "百万": 1e6}
    )
    assert notation._find_stated(parser, "単価(1000g当たり)").units == []


def test_a_declared_cent_is_not_applied_per_carat():
    parser = FloatParser(
        currency_symbols=("$", "USD"), units={"cents": 0.01, "dollars": 1}
    )
    assert notation._find_stated(parser, "Price per Carat ($/ct)").units == []


@pytest.mark.parametrize(
    ("units", "header"),
    [
        ({"cents": 0.01, "dollars": 1}, "Price per Carat (USD/ct)"),
        ({"cents": 0.01, "dollars": 1}, "Price (Dollar / ct)"),
        ({"ct": 0.01, "€": 1}, "Preis (EUR/ct)"),
        ({"K": 1000, "M": 1e6}, "Rate (USD/miles)"),
        ({"Tsd": 1000, "Mio": 1e6}, "Kosten (Euro/miles)"),
    ],
)
def test_a_declared_scale_after_a_currency_and_slash_is_not_applied(units, header):
    parser = FloatParser(currency_symbols=("$", "USD", "€", "EUR"), units=units)
    assert notation._find_stated(parser, header).units == []


def test_a_korean_count_before_per():
    assert notation._split_word("개당") == ["개", "당"]
    parser = FloatParser(currency_symbols=("₩", "원", "KRW"), units={"천": 1000})
    assert notation._find_stated(parser, "금액 (천원 1000개당)").units == ["천"]


@pytest.mark.parametrize(
    ("units", "header"),
    [
        ({"h": 1, "min": 1 / 60, "day": 24}, "Dauer (Tage/Std)"),
        ({"h": 1, "min": 1 / 60, "day": 24}, "Dauer (Std/Tage)"),
        ({"s": 1, "min": 60, "h": 3600}, "Laufzeit (Std/Sek)"),
    ],
)
def test_std_beside_another_time_unit_is_asked_about(units, header):
    assert notation._find_stated(FloatParser(units=units), header).foreign == ["std"]


@pytest.mark.parametrize(
    ("header", "units"),
    [
        ("Arbeitszeit (Std)", ["Std"]),
        ("Arbeitszeit (h)", ["Std"]),
        ("Arbeitszeit (Stunden)", ["Std"]),
        ("Working hours (hrs)", ["Std"]),
        ("Dauer (h/min)", ["Std", "Min"]),
        ("Dauer (Std/Min)", ["Std", "Min"]),
    ],
)
def test_a_field_that_declares_std_means_hours(header, units):
    stated = notation._find_stated(FloatParser(units={"Std": 1, "Min": 1 / 60}), header)
    assert (stated.units, stated.foreign) == (units, [])


def test_accents_do_not_matter():
    assert outcome("HOURS", "Durée (année)") == outcome("HOURS", "Duree (annee)")


def test_korean_scale_joined_to_its_currency():
    assert notation._split_word("천원") == ["천", "원"]
    assert notation._split_word("인원") == ["인원"]  # headcount, not a currency


def test_per_after_the_unit():
    words = [token.text for token in notation._read_header("kg当たり単価(ドル)")]
    assert "kg" not in words


@pytest.mark.parametrize(
    "header",
    [
        "단가 (원 VAT 별도)",
        "금액 (원 포함)",
        "금액 (원 세전)",
        "시급 (원 시간당)",
        "단가 (원 톤당)",
    ],
)
def test_won_before_other_words_in_brackets_is_asked_about(header):
    # Only a word for a price or amount makes 원 "original": "(원 가격)".
    assert outcome("MONEY", header) == "conflict:in KRW"


@pytest.mark.parametrize(
    ("units", "header", "unit"),
    [
        ({"cents": 0.01, "dollars": 1}, "Price cts/lb", "cents"),
        ({"ct": 0.01, "€": 1}, "Preis ct/kg", "ct"),
    ],
)
def test_a_declared_cent_before_a_slash_is_applied(units, header, unit):
    parser = FloatParser(currency_symbols=("$", "€"), units=units)
    assert notation._find_stated(parser, header).units == [unit]


@pytest.mark.parametrize("header", ["Cycle Time Std (h)", "Soll-Std (h)"])
def test_std_beside_the_fields_hours_is_not_asked_about(header):
    assert outcome("HOURS", header) == "unit:h"


@pytest.mark.parametrize("units", [{"h": 1}, {"Std": 1}])
def test_another_unit_of_the_kind_across_a_slash_is_asked_about(units):
    stated = notation._find_stated(FloatParser(units=units), "Dauer (h/min)")
    assert stated.foreign == ["min"]


@pytest.mark.parametrize("header", ["Preis (ct/Einheit)", "Preis (ct/netto)"])
def test_a_declared_cent_in_brackets_before_a_filler_is_applied(header):
    parser = FloatParser(currency_symbols=("€", "EUR"), units={"ct": 0.01, "€": 1})
    assert notation._find_stated(parser, header).units == ["ct"]


@pytest.mark.parametrize("header", ["Rate miles/hour", "Fuel miles/gallon"])
def test_miles_outside_brackets_is_a_distance(header):
    parser = FloatParser(currency_symbols=("€", "EUR"), units={"miles": 1000})
    assert notation._find_stated(parser, header).units == []


def test_won_before_a_word_for_the_source_is_not_the_won():
    assert outcome("MONEY", "금액 (원 데이터)") == "none"


@pytest.mark.parametrize(
    ("units", "header", "unit"),
    [
        ({"천": 1000}, "금액 (천원 데이터)", "천"),
        ({"천": 1000}, "금액 (천원 표기)", "천"),
        ({"천": 1000}, "Sales (천원 values)", "천"),
    ],
)
def test_won_after_a_scale_is_the_won(units, header, unit):
    parser = FloatParser(currency_symbols=("₩", "원", "KRW"), units=units)
    assert notation._find_stated(parser, header).units == [unit]


@pytest.mark.parametrize(
    ("header", "expected"),
    [
        ("가격 (엔 데이터)", "conflict:in JPY"),
        ("금액 (원 표기)", "conflict:in KRW"),
        ("금액 (단위: 원 금액)", "conflict:in KRW"),
    ],
)
def test_yen_and_won_in_won_are_asked_about(header, expected):
    assert outcome("MONEY", header) == expected


@pytest.mark.parametrize(
    ("header", "expected"),
    [
        ("금액 (단위: USD, 원 데이터)", "conflict:in USD"),
        ("금액 (단위: 엔, 원 데이터)", "conflict:in JPY"),
        ("금액 (USD 천, 원 데이터)", "conflict:in USD"),
    ],
)
def test_a_scale_or_unit_word_for_another_currency_does_not_make_won(header, expected):
    parser = FloatParser(currency_symbols=("₩", "원", "KRW"), units={"천": 1000})
    stated = notation._find_stated(parser, header)
    foreign = notation._foreign(
        stated.currencies, notation._accepted_currencies(parser)
    )
    assert "conflict:in " + " or ".join(sorted(foreign)) == expected


@pytest.mark.parametrize(
    ("field", "header", "expected"),
    [
        ("MONEY", "Amount (USD, EUR)", "conflict:in EUR"),
        ("MONEY", "금액 ($, 만원 데이터)", "conflict:in KRW"),
        ("EURO", "Total (USD/EUR)", "conflict:in USD"),
        ("MONEY", "Amount (US$)", "none"),
        ("MONEY", "Amount ($, USD)", "none"),
    ],
)
def test_a_foreign_currency_beside_the_fields_own_is_asked_about(
    field, header, expected
):
    assert outcome(field, header) == expected


def test_a_sign_settled_by_a_code_is_not_another_currency():
    parser = FloatParser(currency_symbols=("C$", "CAD"))
    stated = notation._find_stated(parser, "Total (CAD $)")
    assert notation._foreign(stated.currencies, {"CAD"}) == set()


def test_the_question_names_both_currencies(tmp_path):
    from onboarding_arbiter.core.field_spec import FieldSpec
    from onboarding_arbiter.core.read_table import read_table

    path = tmp_path / "t.tsv"
    path.write_text("금액 ($, 만원 데이터)\n850\n")
    spec = FieldSpec(
        field_name="f",
        display_name="F",
        description="d",
        parser=FIELDS["MONEY"],
        required=True,
    )
    table = read_table(path)
    assert (
        notation.header_conflict(spec, table, "금액 ($, 만원 데이터)")
        == "in KRW or USD, and in '만'"  # the scale is unclear too
    )


@pytest.mark.parametrize(
    ("header", "two"),
    [("Amount (USD, EUR)", True), ("Amount (¥)", False), ("Amount (kr)", False)],
)
def test_the_sender_is_told_of_two_currencies_only_when_both_are_named(
    tmp_path, header, two
):
    from onboarding_arbiter.api import fixed_plan_step, onboard
    from onboarding_arbiter.core.field_spec import FieldSpec
    from tests.fixtures import make_fields, order_id_spec, plan_of, write_file

    net = FieldSpec(
        field_name="net",
        display_name="Net",
        description="d",
        parser=FIELDS["MONEY"],
        required=True,
    )
    path = write_file(tmp_path, f"ID\t{header}\nA\t1\n")
    result = onboard(
        make_fields(order_id_spec(), net),
        path,
        mapping_step=fixed_plan_step(plan_of(order_id="ID", net=header)),
    )
    (issue,) = result.plan.issues
    assert ("more than one currency" in issue.sender_text) == two
    assert ("convert" in issue.sender_text) != two
