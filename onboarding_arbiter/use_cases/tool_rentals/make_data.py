"""
Writes the sample files: six files of 30 to 80 columns and 6000 rows, about the
size of a real job. Everything in them is made up. They take some 90 MB, so
they are not part of the repository; the same code always gives the same data::

    python -m onboarding_arbiter.use_cases.tool_rentals.make_data

The Excel file needs ``xlsxwriter``, which comes with the ``test`` extra.

Entry point: :func:`make_files`.
"""

from __future__ import annotations

import csv
import datetime
import sys
import typing as T
from pathlib import Path

from ..dice import Dice
from .texts import (
    CUSTOMER_LINES,
    DIRECTION_LINES,
    MACHINES,
    REVIEW_LINES,
    SALES_LINES,
    TERMS,
    WORKSHOP_LINES,
    YARD_LINES,
)

DATA_DIR = Path(__file__).absolute().parent / "data"
#: Rows of every file.
N_ROWS = 6000
TAX_RATE = 0.08

STORES = ["WST-1", "WST-3", "NRD-2", "SUD-1", "SUD-4", "EST-2"]
NAMES = ["Alder", "Birch", "Cedar", "Dune", "Ember", "Fjord", "Grove", "Haven"]
TRADES = ["Roofing", "Homes", "Landscaping", "Masonry", "Events", "Farms"]
CLERKS = ["B. Okafor", "L. Marin", "S. Petrov", "D. Yilmaz", "A. Novak"]

#: One rental, with everything any of the files shows.
Row = dict[str, T.Any]
#: A column of a file: what it shows of a rental.
Column = T.Callable[[Row], T.Any]

#: Fewest and most sentences of each text, unless a file says otherwise: for the
#: two the schema wants, those that any machine could have, on top of three to
#: six about this kind of machine.
SENTENCES = {
    "condition": (1, 6),
    "statement": (1, 6),
    "directions": (4, 10),
    "workshop": (4, 10),
    "review": (4, 10),
    "sales": (4, 10),
}


def _days(count: int) -> datetime.timedelta:
    return datetime.timedelta(days=count)


def _text(dice: Dice, lines: list[str]) -> str:
    return " ".join(line.format(n=dice.number(2, 90)) for line in lines)


def _machines(dice: Dice, count: int) -> list[Row]:
    """The machines that are rented again and again."""
    machines = []
    for index in range(count):
        category = dice.pick(list(MACHINES))
        machine = dice.pick(list(MACHINES[category][0]))
        weight = round(MACHINES[category][0][machine] * dice.number(85, 115) / 100, 1)
        machines.append(
            {
                "category": category,
                "machine": machine,
                "model": f"{category[0]}X-{dice.number(100, 130)}",
                "serial": f"{dice.number(10, 99)}K{dice.number(100000, 999999)}",
                "tag": f"A{3000 + index}",
                "weight": weight,
                "payload": round(weight * dice.number(11, 30) / 10),
                "rate": dice.number(18, 320) + dice.pick([0.0, 0.5, 0.95]),
                "purchased": datetime.date(2015, 1, 5) + _days(dice.number(0, 2500)),
                "value": dice.number(8, 400) * 100,
            }
        )
    return machines


def _customers(dice: Dice, count: int) -> list[Row]:
    customers = []
    for index in range(count):
        code = f"{dice.pick('ABCDEFG')}{10000 + index * 37}"
        customers.append(
            {
                "customer": code,
                "name": f"{dice.pick(NAMES)} {dice.pick(TRADES)} {index % 90 + 1}",
            }
        )
    for customer in customers:
        # One in five has its bills sent to another account.
        other = dice.number(1, 5) == 1
        payer = dice.pick(customers) if other else customer
        customer["payer"] = payer["customer"]
    return customers


def _rentals(
    name: str,
    n_rows: int,
    sentences: dict[str, tuple[int, int]],
    two_days_back: bool = False,
) -> list[Row]:
    """
    Rentals with everything any of the files shows.

    :param name: the seed.
    :param two_days_back: make the day agreed on and the day of return alike in
        every way: drawn the same, and with a rent that depends on neither.
    """
    dice = Dice(name)
    sentences = {**SENTENCES, **sentences}
    machines = _machines(dice, 240)
    customers = _customers(dice, 900)
    rows = []
    for index in range(n_rows):
        machine = dice.pick(machines)
        pickup = datetime.date(2024, 1, 8) + _days(index * 900 // n_rows)
        booked = pickup - _days(dice.number(0, 30))
        due = pickup + _days(dice.number(0, 20))
        back = max(pickup, due + _days(dice.pick([0, 0, 0, -3, -2, -1, 1, 2, 3, 5])))
        if two_days_back:
            # The same day in four of ten, else any two in any order.
            back = (
                due if dice.number(1, 10) <= 4 else pickup + _days(dice.number(0, 20))
            )
        invoiced = back + _days(dice.number(0, 9))
        days = (back - pickup).days + 1
        store = dice.pick(STORES)
        rent = round(machine["rate"] * days, 2)
        if two_days_back:
            rent = dice.number(40_00, 900_00) / 100
        fuel = dice.pick([0.0, 0.0, dice.number(400, 6000) / 100])
        delivery = dice.pick([0.0, 0.0, 45.0, 65.0, 90.0])
        damaged = dice.number(1, 4) == 1
        damage = dice.number(1500, 60000) / 100 if damaged else 0.0
        discount = dice.pick([0.0, 0.0, round(rent * 0.05, 2)])
        net = round(rent + fuel + delivery + damage - discount, 2)
        tax = round(net * TAX_RATE, 2)
        _, says, finds = MACHINES[machine["category"]]
        statement = dice.some(says, dice.number(3, len(says)))
        statement += dice.some(CUSTOMER_LINES, dice.number(*sentences["statement"]))
        condition = dice.some(finds, dice.number(3, len(finds)))
        condition += dice.some(YARD_LINES, dice.number(*sentences["condition"]))
        others = {
            key: _text(dice, dice.some(lines, dice.number(*sentences[key])))
            for key, lines in (
                ("directions", DIRECTION_LINES),
                ("workshop", WORKSHOP_LINES),
                ("review", REVIEW_LINES),
                ("sales", SALES_LINES),
            )
        }
        rows.append(
            {
                **machine,
                **dice.pick(customers),
                **others,
                "index": index,
                "id": 104200 + index * 3,
                "invoice": 880000 + index * 7 + dice.number(0, 6),
                "quote": 52000 + index * 2 + dice.number(0, 1),
                "store": store,
                "back_store": dice.pick(STORES) if dice.number(1, 5) == 1 else store,
                "quoted": booked - _days(dice.number(0, 20)),
                "booked": booked,
                "pickup": pickup,
                "due": due,
                "back": back,
                "invoiced": invoiced,
                "posted": invoiced + _days(dice.number(1, 5)),
                "pay_until": invoiced + _days(30),
                "serviced": booked - _days(dice.number(5, 200)),
                "next_service": invoiced + _days(dice.number(5, 200)),
                "days": days,
                "agreed": (due - pickup).days + 1,
                "late": max(0, (back - due).days),
                "hours": dice.number(40, 4200),
                "week": round(machine["rate"] * 4.5, 2),
                "rent": rent,
                "fuel": fuel,
                "delivery": delivery,
                "damage": damage,
                "repair": round(damage * dice.number(5, 18) / 10, 2),
                "discount": discount,
                "net": net,
                "tax": tax,
                "total": round(net + tax, 2),
                "deposit": float(dice.pick([50, 100, 150, 200, 300, 500])),
                "payment": dice.pick(["CARD", "CARD", "CASH", "TRANSFER", "ACCOUNT"]),
                "insured": dice.number(1, 3) == 1,
                "licensed": dice.number(1, 10) > 2,
                "clerk": dice.pick(CLERKS),
                # One in ten has nothing to say.
                "statement": "" if dice.number(1, 10) == 1 else _text(dice, statement),
                "condition": _text(dice, condition),
            }
        )
    return rows


def _get(key: str) -> Column:
    return lambda row: row[key]


def _us(key: str) -> Column:
    return lambda row: row[key].strftime("%m/%d/%Y")


def _usd(key: str) -> Column:
    return lambda row: f"${row[key]:,.2f}"


def _flag(key: str, yes: str, no: str) -> Column:
    return lambda row: yes if row[key] else no


def _number(key: str, prefix: str) -> Column:
    return lambda row: f"{prefix}{row[key]}"


def _named(key: str, names: dict[str, str]) -> Column:
    return lambda row: names[row[key]]


def _fixed(value: T.Any) -> Column:
    return lambda row: value


def _any_of(*options: str) -> Column:
    """Something that has nothing to do with the rental."""
    dice = Dice(" ".join(options))
    return lambda row: dice.pick(options)


def _any_number(low: int, high: int, prefix: str = "") -> Column:
    dice = Dice(f"{prefix}{low}-{high}")
    return lambda row: f"{prefix}{dice.number(low, high)}"


def _clear_names() -> dict[str, Column]:
    return {
        "Rental No": _number("id", "RC-"),
        "Quote No": _number("quote", "Q-"),
        "Invoice No": _number("invoice", "INV-"),
        "Pickup Store": _get("store"),
        "Return Store": _get("back_store"),
        "Region": _any_of("Plains", "Coast", "Hills"),
        "Customer No": _get("customer"),
        "Bill-to Account": _get("payer"),
        "Customer Name": _get("name"),
        "Customer Type": _any_of("Trade", "Private"),
        "Machine Category": lambda r: r["category"].capitalize(),
        "Machine": _get("machine"),
        "Model": _get("model"),
        "Serial Number": _get("serial"),
        "Asset Tag": _get("tag"),
        "Weight (kg)": _get("weight"),
        "Max Load (kg)": _get("payload"),
        "Purchased": _get("purchased"),
        "Quote Date": _get("quoted"),
        "Booking Date": _get("booked"),
        "Pickup Date": _get("pickup"),
        "Due Date": _get("due"),
        "Return Date": _get("back"),
        "Invoice Date": _get("invoiced"),
        "Posting Date": _get("posted"),
        "Last Service": _get("serviced"),
        "Next Service": _get("next_service"),
        "Days Agreed": _get("agreed"),
        "Days Rented": _get("days"),
        "Days Late": _get("late"),
        "Hour Meter": _get("hours"),
        "Daily Rate": _get("rate"),
        "Weekly Rate": _get("week"),
        "Rent": _get("rent"),
        "Fuel Fee": _get("fuel"),
        "Delivery Fee": _get("delivery"),
        "Damage Fee": _get("damage"),
        "Repair Cost": _get("repair"),
        "Discount": _get("discount"),
        "Net Amount": _get("net"),
        "Sales Tax": _get("tax"),
        "Total Due": _get("total"),
        "Currency": _fixed("USD"),
        "Deposit": _get("deposit"),
        "Replacement Value": _get("value"),
        "Payment Method": lambda r: r["payment"].capitalize(),
        "Payment Terms": _any_of("30 days", "14 days", "at once"),
        "Protection Plan": _flag("insured", "Yes", "No"),
        "Delivered": _flag("delivery", "Yes", "No"),
        "License Checked": _flag("licensed", "Yes", "No"),
        "Condition Notes": _get("condition"),
        "Workshop Report": _get("workshop"),
        "Customer Statement": _get("statement"),
        "Shop Review": _get("review"),
        "Delivery Directions": _get("directions"),
        "Sales Remarks": _get("sales"),
        "Contract Terms": _fixed(TERMS),
        "Clerk": _get("clerk"),
        "Promotion": _fixed(""),
        "Export": _fixed("complete"),
    }


def _abbreviations() -> dict[str, Column]:
    codes = {name: name[:3] for name in MACHINES}
    codes |= {"DRILLING": "DRL", "LIFTING": "LFT", "EARTHMOVING": "ERT"}
    codes |= {"POWER": "PWR", "CLEANING": "CLN"}
    pay = {"CARD": "CC", "CASH": "CSH", "TRANSFER": "WIRE", "ACCOUNT": "ACCT"}

    def picked_up(row: Row) -> str:
        # Now and then nobody wrote the day down.
        return "tbd" if row["index"] % 500 == 7 else _us("pickup")(row)

    return {
        "RNT NO": _get("id"),
        "QTE NO": _get("quote"),
        "INV NO": _get("invoice"),
        "ST OUT": _get("store"),
        "ST IN": _get("back_store"),
        "CUST": _get("customer"),
        "BILL TO": _get("payer"),
        "CUST NM": _get("name"),
        "CAT": _named("category", codes),
        "MACH": _get("machine"),
        "MDL": _get("model"),
        "SER": _get("serial"),
        "AST TAG": _get("tag"),
        "WT": lambda r: f"{r['weight']} kg",
        "MAX LD": lambda r: f"{r['payload']} kg",
        "DT QTE": _us("quoted"),
        "DT BKD": _us("booked"),
        "DT OUT": picked_up,
        "DT DUE": _us("due"),
        "DT IN": _us("back"),
        "DT INV": _us("invoiced"),
        "DT SVC": _us("serviced"),
        "DYS AGR": _get("agreed"),
        "DYS OUT": _get("days"),
        "DYS LT": _get("late"),
        "HRS": _get("hours"),
        "RT DAY": _usd("rate"),
        "RT WK": _usd("week"),
        "RENT": _usd("rent"),
        "FUEL": _usd("fuel"),
        "DLV": _usd("delivery"),
        "DMG": _usd("damage"),
        "DISC": lambda r: f"({r['discount']:,.2f})",
        "NET": _usd("net"),
        "TX": _usd("tax"),
        "TOT": _usd("total"),
        "DEP": _usd("deposit"),
        "PAY": _named("payment", pay),
        "TRM": _any_of("N30", "N14", "COD"),
        "INS": _flag("insured", "Y", "N"),
        "DLVD": _flag("delivery", "Y", "N"),
        "LIC": _flag("licensed", "Y", "N"),
        "YD CHK": _get("condition"),
        "WKSHP": _get("workshop"),
        "CUST STMT": _get("statement"),
        "SRVY": _get("review"),
        "DLV INSTR": _get("directions"),
        "CLK": _get("clerk"),
    }


def _vague_names() -> dict[str, Column]:
    group = {
        "CUTTING": "Saws",
        "DRILLING": "Drills",
        "LIFTING": "Lifts",
        "EARTHMOVING": "Digging",
        "POWER": "Generators and air",
        "CLEANING": "Washers",
    }
    return {
        "Ref 1": _number("invoice", "INV"),
        "Ref 2": _number("id", "RENTAL-"),
        "Ref 3": _number("quote", "QUOTE-"),
        "From": _get("store"),
        "Back At": _get("back_store"),
        "Renter": _get("customer"),
        "Payer": _get("payer"),
        "Group": _named("category", group),
        "Unit": _get("machine"),
        "Type": _get("model"),
        "Maker No": _get("serial"),
        "Own No": _get("tag"),
        "Mass": _get("weight"),
        "Carries": _get("payload"),
        "Offered": _get("quoted"),
        "Reserved": _get("booked"),
        "Out": _get("pickup"),
        "Planned": _get("due"),
        "In": _get("back"),
        "Billed": _get("invoiced"),
        "Serviced": _get("serviced"),
        "Span 1": _get("agreed"),
        "Span 2": _get("days"),
        "Over": _get("late"),
        "Per Day": _get("rate"),
        "Per Week": _get("week"),
        "Held": _get("deposit"),
        "Breakage": _get("damage"),
        "Levy": _get("tax"),
        "Sum 1": _get("rent"),
        "Sum 2": _get("net"),
        "Sum 3": _get("total"),
        "Settled By": lambda r: r["payment"].lower(),
        "Cover": _flag("insured", "yes", "no"),
        "Brought": _flag("delivery", "yes", "no"),
        "Text 1": _get("review"),
        "Text 2": _get("statement"),
        "Text 3": _get("workshop"),
        "Text 4": _get("directions"),
        "Text 5": _get("condition"),
        "Text 6": _get("sales"),
    }


def _misleading_names() -> dict[str, Column]:
    return {
        "Serial": lambda r: r["index"] + 1,
        "Contract": _any_of("standard", "frame"),
        "Rental Type": _any_of("walk-in", "phone", "web"),
        "Document": _number("id", "RC"),
        "Invoice": _number("invoice", "IV"),
        "Quote": _number("quote", "QT"),
        "Order Ref": _any_number(1000, 9999, "PO"),
        "Store": _get("back_store"),
        "Handed Out By": _get("store"),
        "Region": _any_of("Plains", "Coast", "Hills"),
        "District": _any_number(1, 12),
        "Customer": _get("name"),
        "Renter Account": _get("customer"),
        "Billing Customer": _get("payer"),
        "Customer Since": _any_number(2001, 2023),
        "Customer Rating": _any_of("A", "B", "C"),
        "Category": _any_of("Trade", "Private", "Public"),
        "Line": lambda r: r["category"].lower(),
        "Machine": _get("machine"),
        "Model": _get("model"),
        "Maker Number": _get("serial"),
        "Fleet Tag": _get("tag"),
        "Weight": _any_of("light", "medium", "heavy"),
        "Machine kg": _get("weight"),
        "Max Load": _get("payload"),
        "Color": _any_of("yellow", "orange", "green"),
        "Purchased": _us("purchased"),
        "Quoted": _us("quoted"),
        # When accounting booked the invoice, not when the machine was booked.
        "Booking Date": _us("posted"),
        "Reserved On": _us("booked"),
        "Left Store": _us("pickup"),
        # When the machine was to be back; Checked In is when it was.
        "Return Date": _us("due"),
        "Checked In": _us("back"),
        "Invoice Date": _us("invoiced"),
        # When the invoice is to be paid.
        "Due Date": _us("pay_until"),
        "Last Service": _us("serviced"),
        "Next Service": _us("next_service"),
        "Days": _get("agreed"),
        "Days Out": _get("days"),
        "Days Late": _get("late"),
        "Hour Meter": _get("hours"),
        "Trips": _any_number(1, 3),
        "Accessories": _any_number(0, 8),
        "Rate": _fixed("8.00"),
        "Day Price": _usd("rate"),
        "Week Price": _usd("week"),
        "Rent": _usd("rent"),
        "Fuel": _usd("fuel"),
        "Transport": _usd("delivery"),
        "Damage": _flag("damage", "yes", "no"),
        "Charged for Breakage": _usd("damage"),
        "Repair Cost": _usd("repair"),
        "Rebate": _usd("discount"),
        # Without the tax.
        "Total": _usd("net"),
        "Tax Class": _any_of("T1", "T2"),
        "Added Tax": _usd("tax"),
        "Amount Payable": _usd("total"),
        "Deposit": _any_of("returned", "open"),
        "Security Held": _usd("deposit"),
        "Payment": _any_of("paid", "open", "partly"),
        "Settled With": lambda r: r["payment"].capitalize(),
        "Insured Value": _usd("value"),
        "Plan Bought": _flag("insured", "Y", "N"),
        "Delivered": _flag("delivery", "Y", "N"),
        "License Seen": _flag("licensed", "Y", "N"),
        "Cleaned": _any_of("Y", "N"),
        "Condition": _any_of("good", "fair", "poor"),
        "Inspection Report": _get("workshop"),
        "Yard Sheet": _get("condition"),
        "Customer Comments": _get("review"),
        "Said at Return": _get("statement"),
        "Statement": _get("sales"),
        "Notes": _get("directions"),
        "Terms": _fixed(TERMS),
        "Clerk": _get("clerk"),
        "Shift": _any_of("early", "late"),
        "Campaign": _fixed(""),
        "Old Number": _fixed(""),
        "Batch": _any_number(1, 40, "B"),
        "Export": _fixed("ok"),
    }


def _missing_and_bad() -> dict[str, Column]:
    def total(row: Row) -> str:
        # Seven of twenty are somewhere else.
        return "see invoice" if row["index"] % 20 < 7 else _usd("total")(row)

    return {
        "Contract No": _get("id"),
        "Invoice No": _get("invoice"),
        "Store": _get("store"),
        "Customer No": _get("customer"),
        "Customer Name": _get("name"),
        "Category": _get("category"),
        "Machine": _get("machine"),
        "Model": _get("model"),
        "Serial No": _get("serial"),
        "Asset Tag": _get("tag"),
        "Machine Weight": lambda r: f"{r['weight']:.1f} kg",
        "Booked": _get("booked"),
        "Date Out": _get("pickup"),
        "Date Due": _get("due"),
        "Date Returned": _get("back"),
        "Date Invoiced": _get("invoiced"),
        "Last Service": _get("serviced"),
        "Days Late": _get("late"),
        "Daily Rate": _usd("rate"),
        "Deposit": _usd("deposit"),
        "Damage Charge": _usd("damage"),
        "Total Charge": total,
        "Paid By": lambda r: r["payment"].lower(),
        "Delivered": _flag("delivery", "yes", "no"),
        "Inspection Notes": _get("condition"),
        "Workshop Notes": _get("workshop"),
        "Shop Review": _get("review"),
        "Directions": _get("directions"),
        "Account Remarks": _get("sales"),
        "Terms": _fixed(TERMS),
        "Clerk": _get("clerk"),
        "Region": _any_of("Plains", "Coast", "Hills"),
        "Season": _any_of("low", "high"),
        "Export": _fixed("ok"),
    }


def _undecidable_dates() -> dict[str, Column]:
    # No days, no rate, and no invoice date: those would tell which of the two
    # days back is the agreed one. Nor do the amounts; see two_days_back.
    return {
        "Contract No": _number("id", "C"),
        "Pickup Store": _get("store"),
        "Customer No": _get("customer"),
        "Bill To": _get("payer"),
        "Category": _get("category"),
        "Machine": _get("machine"),
        "Serial No": _get("serial"),
        "Weight": _get("weight"),
        "Date Booked": _get("booked"),
        "Date Out": _get("pickup"),
        "Back 1": _get("due"),
        "Back 2": _get("back"),
        "Last Service": _get("serviced"),
        "Hour Meter": _get("hours"),
        "Deposit": _get("deposit"),
        "Damage Fee": _get("damage"),
        "Sales Tax": _get("tax"),
        "Total Charge": _get("total"),
        "Payment Method": _get("payment"),
        "Protection Plan": _flag("insured", "yes", "no"),
        "Delivered": _flag("delivery", "yes", "no"),
        "Yard Check": _get("condition"),
        "Workshop": _get("workshop"),
        "Customer Statement": _get("statement"),
        "Shop Review": _get("review"),
        "Directions": _get("directions"),
        "Terms": _fixed(TERMS),
        "Clerk": _get("clerk"),
        "Region": _any_of("Plains", "Coast", "Hills"),
        "Export": _fixed("ok"),
    }


class SampleFile(T.NamedTuple):
    """
    How one sample file is made.
    """

    columns: T.Callable[[], dict[str, Column]]
    seed: str
    # Which text is the longest differs, or length alone would tell them apart.
    sentences: dict[str, tuple[int, int]] = {}
    two_days_back: bool = False

    def rows(self, n_rows: int = N_ROWS) -> list[Row]:
        """The rentals in it, which are the truth about its columns."""
        return _rentals(self.seed, n_rows, self.sentences, self.two_days_back)


#: Every sample file by its name.
FILES: dict[str, SampleFile] = {
    "01-clear-names.xlsx": SampleFile(_clear_names, "clear"),
    "02-abbreviations.tsv": SampleFile(_abbreviations, "short"),
    "03-vague-names.csv": SampleFile(
        _vague_names,
        "vague",
        sentences={"condition": (3, 8), "statement": (0, 3), "review": (9, 13)},
    ),
    "04-misleading-names.tsv": SampleFile(
        _misleading_names,
        "misleading",
        sentences={"condition": (0, 3), "statement": (1, 4), "workshop": (12, 14)},
    ),
    "05-missing-and-bad.tsv": SampleFile(_missing_and_bad, "missing"),
    "06-undecidable-dates.tsv": SampleFile(
        _undecidable_dates, "undecidable", two_days_back=True
    ),
}


def _write_text(path: Path, header: list[str], cells: T.Iterable[list[T.Any]]) -> None:
    separator = ";" if path.suffix == ".csv" else "\t"
    with path.open("w", encoding="utf-8", newline="") as file:
        writer = csv.writer(file, delimiter=separator, lineterminator="\n")
        writer.writerow(header)
        writer.writerows(cells)


def _write_excel(path: Path, header: list[str], cells: T.Iterable[list[T.Any]]) -> None:
    """With true date and number cells, and a hidden sheet of lists."""
    import xlsxwriter

    with xlsxwriter.Workbook(path) as workbook:
        date_format = workbook.add_format({"num_format": "mm/dd/yyyy"})
        sheet = workbook.add_worksheet("Rentals")
        sheet.write_row(0, 0, header)
        for r, values in enumerate(cells, start=1):
            for c, value in enumerate(values):
                if isinstance(value, datetime.date):
                    sheet.write_datetime(r, c, value, date_format)
                else:
                    sheet.write(r, c, value)
        lists = workbook.add_worksheet("Lists")
        lists.write_column(0, 0, ["Store", *STORES])
        lists.hide()


def make_files(
    folder: Path = DATA_DIR,
    n_rows: int = N_ROWS,
    names: T.Iterable[str] = tuple(FILES),
) -> list[Path]:
    """
    Write sample files into a folder, by default all of them in full size.
    """
    folder.mkdir(parents=True, exist_ok=True)
    paths = []
    for name in names:
        sample = FILES[name]
        columns = sample.columns()
        cells = ([get(row) for get in columns.values()] for row in sample.rows(n_rows))
        path = folder / name
        write = _write_excel if path.suffix == ".xlsx" else _write_text
        # A file that is there is a whole file, also after Ctrl-C.
        part = path.with_name(f"part-{name}")
        write(part, list(columns), cells)
        part.replace(path)
        paths.append(path)
    return paths


if __name__ == "__main__":
    for written in make_files(names=sys.argv[1:] or tuple(FILES)):
        print(f"{written.name}: {written.stat().st_size / 1e6:.0f} MB")
