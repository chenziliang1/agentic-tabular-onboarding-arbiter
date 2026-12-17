"""
Writes the sample files. Everything in them is made up. The same code always
gives the same files; a test checks that the committed ones are current::

    python -m onboarding_arbiter.use_cases.repair_requests.make_data

Besides the two texts the schema wants, the files hold others written by hand:
how to get in, what the tenant thought of the visit, and remarks of the planner.

Entry point: :func:`make_files`.
"""

from __future__ import annotations

import datetime
import random
import typing as T
from pathlib import Path

DATA_DIR = Path(__file__).absolute().parent / "data"

#: Per kind of trouble: the asset, what the tenant says, what the technician says.
TROUBLES: list[tuple[str, str, list[str], list[str]]] = [
    (
        "Plumbing",
        "Kitchen sink",
        [
            "The kitchen sink has been draining very slowly since the weekend and now it does not drain at all.",
            "When I run the dishwasher, dirty water comes up into the sink and it smells awful.",
            "I tried a plunger twice and some hot water with vinegar, and it only got worse.",
            "There is a small puddle in the cabinet under the sink every morning, so I think something leaks as well.",
            "My neighbor downstairs says there is a stain on the ceiling right below my kitchen.",
        ],
        [
            "Found the trap packed with grease and a piece of a sponge stuck at the bend.",
            "Took the trap apart, cleaned it, and ran a 15 ft snake down the branch line until it came back clean.",
            "Replaced the two slip joint washers, which were flat and had been weeping into the cabinet.",
            "Filled both bowls and let them go at the same time, no backing up and no drips at the joints.",
            "Dried the cabinet floor and left the doors open so that the board can air out.",
        ],
    ),
    (
        "Heating",
        "Bedroom radiator",
        [
            "The radiator in the bedroom stays cold even when I turn the knob all the way up.",
            "All the other rooms are warm, so it must be something with this one radiator.",
            "It makes a gurgling noise in the evening, as if somebody was pouring water inside of it.",
            "We measured 59 degrees in the room this morning and we have a baby sleeping in there.",
            "Last winter the same thing happened and it came back after about two weeks.",
        ],
        [
            "Radiator was cold at the top and lukewarm at the bottom, so there was air in it.",
            "Bled it until water came out without spitting, took about half a liter.",
            "The pin of the thermostatic valve was stuck in the closed position, freed it and put some grease on it.",
            "Topped up the system to 1.5 bar, it had dropped to 0.9.",
            "Checked the flow and return pipes by hand after twenty minutes, both hot.",
        ],
    ),
    (
        "Electrical",
        "Living room outlets",
        [
            "Half of the outlets in the living room stopped working last night while we were watching television.",
            "The switch in the panel looks fine to me, I flipped it off and on again and nothing happened.",
            "One of the outlets near the window has a brown mark and feels warm when you touch it.",
            "We are using an extension cord from the hallway now, which is not safe with the kids running around.",
            "It started right after I plugged in the new space heater, if that helps.",
        ],
        [
            "Traced the dead circuit to the outlet by the window, the neutral had burned off the back stab.",
            "Cut the wire back to clean copper and put in a new receptacle with the screws, not the push-in holes.",
            "Opened the other four outlets on the same run and tightened all of the connections.",
            "Breaker tested good, left it in place.",
            "Put a 12 amp load on the circuit for fifteen minutes and nothing got warm.",
        ],
    ),
    (
        "Elevator",
        "Passenger elevator",
        [
            "The elevator stopped between the second and the third floor with my mother in it, and it took ten minutes until it moved.",
            "Since then the doors open and close several times before it goes anywhere.",
            "There is a loud bang every time it passes the first floor.",
            "Somebody put a paper sign on it, but people keep using it because there are a lot of older tenants here.",
            "The light inside flickers too, and the alarm button does not seem to do anything.",
        ],
        [
            "Car door kept reopening because the light curtain was dirty and one of the emitters was out of line.",
            "Cleaned both strips and set the bracket straight, then ran thirty door cycles without a fault.",
            "Found a loose guide shoe on the car frame, that was the bang at the first floor, replaced the liner and torqued the bolts.",
            "Read out the controller, eleven door faults in the last week, cleared the log.",
            "Tested the alarm and the phone line from inside of the car, the operator answered both times.",
        ],
    ),
    (
        "Roofing",
        "Top floor ceiling",
        [
            "Water is coming through the ceiling of the top floor apartment whenever it rains hard.",
            "We have two buckets in the hallway, and the paint is hanging down like a balloon.",
            "It is always in the same corner, close to the chimney.",
            "The wallpaper has started to peel off and there are black spots behind the dresser.",
            "I sent pictures by email last month, but I never got an answer.",
        ],
        [
            "Went up on the roof, the flashing on the uphill side of the chimney had lifted about two inches.",
            "Pulled the old sealant, set the flashing back with new fasteners, and sealed it with two coats.",
            "Swapped four cracked shingles next to it and cleared the leaves out of the valley.",
            "Ran a garden hose over the area for twenty minutes, dry on the inside.",
            "Drained the bubble in the ceiling, the drywall needs a week to dry before anyone paints it.",
        ],
    ),
    (
        "Doors",
        "Front entrance door",
        [
            "The front door of the building does not close by itself anymore and stands open all night.",
            "You have to pull it very hard, and even then the lock does not catch half of the time.",
            "Two packages were stolen from the lobby this week and people are getting nervous.",
            "The key gets stuck, I had to ring the bell of a neighbor yesterday to get in.",
            "There is also a cold draft all the way up to the second floor because of it.",
        ],
        [
            "The closer had lost its oil and was not pulling the door shut, mounted a new one of the same size.",
            "Set the closing speed to five seconds and gave it a bit of latching action at the end.",
            "Strike plate was a quarter inch too low since the door had sagged, shimmed the lower hinge and moved the plate.",
            "Flushed the cylinder and put in dry graphite, three different tenant keys turn freely now.",
            "Opened and let go of the door twenty times, latched every time.",
        ],
    ),
    (
        "Ventilation",
        "Bathroom fan",
        [
            "The fan in the bathroom makes a grinding noise and hardly moves any air.",
            "After a shower the mirror and the walls are wet for hours.",
            "We see mold coming back in the corners although we clean it every week.",
            "If I hold a sheet of paper against the grille, it just falls down.",
            "It used to switch off by itself, now it runs all night unless I use the breaker.",
        ],
        [
            "Fan wheel was full of lint and rubbing on the housing, the bearing was gone.",
            "Put in a new motor with wheel, part number is on the sticker inside of the housing.",
            "The duct had come off the collar above the ceiling, slid it back on and fixed it with foil tape.",
            "Set the run-on timer to fifteen minutes.",
            "Measured 78 cfm at the grille, it was under 20 when I came in.",
        ],
    ),
    (
        "Hot water",
        "Water heater",
        [
            "We have had no hot water since Thursday, it is only lukewarm for a minute and then ice cold.",
            "The heater in the closet makes popping sounds, like popcorn.",
            "There is a little rusty water on the floor next to it, I put a towel down.",
            "I have to heat water on the stove to wash the children.",
            "The small light on the front used to be green, and now it blinks red.",
        ],
        [
            "Lower heating element was burned through and the thermostat was reading thirty degrees too high.",
            "Shut off power and water, drained the tank, and took out about two gallons of scale.",
            "Fitted a new element with gasket and a new thermostat, set it to 120.",
            "The drip came from the relief valve, replaced it and piped it to the floor drain.",
            "Waited for a full cycle, 119 degrees at the bathroom faucet.",
        ],
    ),
]

#: What tenants add to any report.
REPORTER_LINES = [
    "Please send somebody soon, this has been going on for far too long.",
    "I have already told the janitor about it, but he said I have to write to you.",
    "I do not know whether it has anything to do with the construction next door.",
    "It was fine when we moved in two years ago.",
    "We are worried that it will get worse over the holidays.",
    "I would rather have it looked at now than pay for something bigger later.",
    "I can be reached by phone in the evening if you have any questions about it.",
    "I am not a technical person, so I hope this explains it well enough.",
    "I took a short video of it in case you need to see it.",
]

#: What technicians add to any report.
TECHNICIAN_LINES = [
    "Took photos before and after and put them with the job.",
    "Used parts from the van, nothing had to be ordered.",
    "Cleaned up the work area and took the old parts with me.",
    "Explained to the tenant what was wrong and what to watch out for.",
    "Should be looked at again at the next yearly inspection.",
    "The rest of the installation is old but in working order, no further work needed now.",
    "Wiped everything down and checked it once more before leaving.",
    "Wrote the date on the new part with a marker.",
    "Left a card with the number of the office on the table.",
]

#: How to get in: a text about the visit, not about the problem or the work.
ACCESS_LINES = [
    "Please use the side entrance, the front is closed after six.",
    "The key is with the concierge, ask for the blue tag.",
    "Dog in the apartment, friendly, but please call before you open the door.",
    "Tenant works nights, do not ring before noon.",
    "Park behind the building, the spots in front belong to the bakery.",
    "The code for the gate changes every month, call the office to get it.",
    "Third floor on the left, the name on the bell is the one of the previous tenant.",
    "Somebody is home on weekdays after four, otherwise leave a card.",
    "The utility room is locked, the janitor has the only key and is in from seven to three.",
    "Please take off your shoes or wear covers, the carpet is new.",
    "The elevator needs a chip, the concierge lends one out against an ID.",
    "If nobody opens, call the daughter, her number is in the file.",
]

#: What tenants thought of the visit: it mentions a repair without describing it.
FEEDBACK_LINES = [
    "The technician was on time and very polite.",
    "I had to take a whole day off work for this visit.",
    "Nobody called me before coming, which I found annoying.",
    "Everything has been working since then, thank you very much.",
    "He explained what he was doing and left everything clean.",
    "I would have liked to get a message when the job was closed.",
    "It took three calls until somebody picked up the phone.",
    "Four stars, because the waiting time was too long.",
    "The young man did a great job and even helped me move the shelf.",
    "I am still waiting for an answer about the rent reduction.",
    "All in all I am satisfied with the service this time.",
    "The first appointment was cancelled without giving a reason.",
    "I would recommend to offer appointments in the evening too.",
]

#: Remarks of the planner: about the schedule and the paperwork.
PLANNER_LINES = [
    "Moved to Tuesday because the morning tour was already full.",
    "Left a voicemail, no call back yet, will try again tomorrow.",
    "Combined with the other request in the same street to save a trip.",
    "Waiting for the approval of the owner, reminder sent.",
    "Quote goes over the limit, needs a second signature.",
    "Handed over to the late shift, they have a van free.",
    "Tenant asked for another date, offered Thursday or Friday.",
    "Invoice of the supplier is still missing, do not close before it is here.",
    "Wrong cost center on the form, corrected with accounting.",
    "Assigned to the north team, the south team is short on people this week.",
    "Contract runs out in the fall, check the rates before the next order.",
    "Called twice about the status, told them it is on the list.",
]

#: The same notice in every row of a file.
SAFETY_NOTICE = (
    "Before starting work, switch off the supply, secure it against being switched "
    "on again, and check that it is off. Wear protective equipment as laid down in "
    "the house rules. Report every accident to the office on the same day. Work on "
    "gas lines is only allowed for certified staff. Keep escape routes clear at all "
    "times, and do not leave tools unattended."
)

BUILDINGS = ["NW-01", "NW-04", "NW-07", "SE-02", "SE-11", "HB-03", "HB-05", "OT-09"]
#: The part of town of a building, by the letters of its code.
REGIONS = {"NW": "North", "SE": "South", "HB": "Harbor", "OT": "Old Town"}
DEPOTS = ["DP-01", "DP-02", "DP-03"]
#: One repair request, with everything any of the files shows.
Row = dict[str, T.Any]
PEOPLE = ["R. Alvarez", "T. Nowak", "J. Osei", "M. Lindqvist", "K. Tanaka"]


class Dice:
    """
    Random choices built on ``random()`` alone, the one method whose numbers
    Python promises to keep across versions.
    """

    def __init__(self, seed: str):
        self._random = random.Random(seed).random

    def number(self, low: int, high: int) -> int:
        """A whole number from low to high, both included."""
        return low + int(self._random() * (high - low + 1))

    def pick(self, options: T.Sequence[T.Any]) -> T.Any:
        """One of the options."""
        return options[self.number(0, len(options) - 1)]

    def some(self, options: T.Sequence[T.Any], count: int) -> list[T.Any]:
        """Different options, in random order."""
        left = list(options)
        return [left.pop(self.number(0, len(left) - 1)) for _ in range(count)]


#: Fewest and most sentences of each text, unless a file says otherwise: those
#: added to three to five about the trouble itself, and those of other texts.
SENTENCES = {
    "problem": (1, 7),
    "work": (1, 7),
    "access": (4, 10),
    "feedback": (4, 10),
    "planner": (4, 10),
}


def _story(dice: Dice, own: list[str], common: list[str], more: tuple[int, int]) -> str:
    """
    A text of about 50 to 200 words: first what is special, then the rest.
    """
    parts = dice.some(own, dice.number(3, len(own)))
    parts += dice.some(common, dice.number(*more))
    return " ".join(parts)


def _remarks(dice: Dice, lines: list[str], count: tuple[int, int]) -> str:
    return " ".join(dice.some(lines, dice.number(*count)))


def _requests(
    name: str, n_rows: int, sentences: dict[str, tuple[int, int]]
) -> list[Row]:
    """
    Repair requests with everything any of the files shows.

    :param name: the seed.
    """
    dice = Dice(name)
    sentences = {**SENTENCES, **sentences}
    rows = []
    day = datetime.date(2026, 1, 5)
    for index in range(n_rows):
        day += datetime.timedelta(days=dice.number(0, 2))
        kind, asset, problem, work = dice.pick(TROUBLES)
        completed = day + datetime.timedelta(days=dice.number(0, 20))
        hours = dice.number(2, 24) / 4
        labor = round(hours * 62, 2)
        materials = dice.number(0, 30_000) / 100
        rows.append(
            {
                "id": f"{4100 + index * 3}",
                "building": dice.pick(BUILDINGS),
                "depot": dice.pick(DEPOTS),
                "reported": day,
                # A promise can be kept or broken, so it is in no fixed order
                # with the day the repair was finished.
                "due": day + datetime.timedelta(days=dice.number(3, 14)),
                "completed": completed,
                "invoiced": completed + datetime.timedelta(days=dice.number(1, 30)),
                "installed": datetime.date(2004, 3, 1)
                + datetime.timedelta(days=dice.number(0, 6000)),
                "inspected": day - datetime.timedelta(days=dice.number(20, 400)),
                "priority": dice.pick(["LOW", "NORMAL", "NORMAL", "URGENT"]),
                "hours": hours,
                "labor": labor,
                "materials": materials,
                "cost": round(labor + materials, 2),
                "kind": kind,
                "asset": asset,
                "tag": f"{kind[:2].upper()}-{dice.number(1000, 9999)}",
                "technician": dice.pick(PEOPLE),
                "problem": _story(dice, problem, REPORTER_LINES, sentences["problem"]),
                "work": _story(dice, work, TECHNICIAN_LINES, sentences["work"]),
                "access": _remarks(dice, ACCESS_LINES, sentences["access"]),
                "feedback": _remarks(dice, FEEDBACK_LINES, sentences["feedback"]),
                "planner": _remarks(dice, PLANNER_LINES, sentences["planner"]),
                "result": dice.pick(["Fixed", "Fixed", "Fixed", "Referred"]),
            }
        )
    return rows


Column = T.Callable[[Row], T.Any]


def _get(key: str) -> Column:
    return lambda row: row[key]


def _us(key: str) -> Column:
    return lambda row: row[key].strftime("%m/%d/%Y")


def _usd(key: str) -> Column:
    return lambda row: f"${row[key]:,.2f}"


def _write(path: Path, rows: list[Row], columns: dict[str, Column]):
    lines = ["\t".join(columns)]
    lines += ["\t".join(str(get(row)) for get in columns.values()) for row in rows]
    path.write_text("\n".join(lines) + "\n", encoding="utf-8", newline="\n")


def _clear_names(path: Path, rows: list[Row]) -> None:
    _write(
        path,
        rows,
        {
            "Ticket No": lambda r: f"T-{r['id']}",
            "Building": _get("building"),
            "Date Reported": _get("reported"),
            "Due Date": _get("due"),
            "Date Completed": _get("completed"),
            "Priority": _get("priority"),
            "Technician": _get("technician"),
            "Problem Description": _get("problem"),
            "Access Instructions": _get("access"),
            "Work Performed": _get("work"),
            "Tenant Feedback": _get("feedback"),
            "Labor Hours": _get("hours"),
            "Total Cost": _usd("cost"),
        },
    )


def _vague_names(path: Path, rows: list[Row]) -> None:
    _write(
        path,
        rows,
        {
            "Ref": lambda r: f"R{r['id']}",
            "Site": _get("building"),
            "Opened": _us("reported"),
            "Closed": _us("completed"),
            "Level": lambda r: {"URGENT": "P1", "NORMAL": "P2", "LOW": "P3"}[
                r["priority"]
            ],
            "Text 1": _get("feedback"),
            "Text 2": _get("work"),
            "Text 3": _get("access"),
            "Text 4": _get("problem"),
            "Text 5": _get("planner"),
            "Labor": _usd("labor"),
            "Materials": _usd("materials"),
            "Sum": _usd("cost"),
        },
    )


def _misleading_names(path: Path, rows: list[Row]) -> None:
    _write(
        path,
        rows,
        {
            "Request No": _get("id"),
            "Building Code": _get("building"),
            "Description": _get("asset"),
            "Problem Type": _get("kind"),
            "Notes": _get("problem"),
            "Reported": _get("reported"),
            "Finished": _get("completed"),
            "Urgency": lambda r: r["priority"].lower(),
            "Resolution": _get("result"),
            "Remarks": _get("work"),
            "Comments": _get("planner"),
            "Cost": _get("cost"),
        },
    )


def _mixed_up_texts(path: Path, rows: list[Row]) -> None:
    # In every second row the two texts are in each other's column, so neither
    # column holds either field.
    for index, row in enumerate(rows):
        pair = (row["problem"], row["work"])
        row["first"], row["second"] = pair if index % 2 == 0 else pair[::-1]
    _write(
        path,
        rows,
        {
            "Request ID": lambda r: f"RQ{r['id']}",
            "Building": _get("building"),
            "Reported Date": _get("reported"),
            "Completed Date": _get("completed"),
            "Priority": _get("priority"),
            "Entry A": _get("first"),
            "Entry B": _get("second"),
            "Access": _get("access"),
            "Repair Cost": _get("cost"),
        },
    )


def _no_work_text(path: Path, rows: list[Row]) -> None:
    _write(
        path,
        rows,
        {
            "Ticket Number": _get("id"),
            "Building": _get("building"),
            "Date Reported": _get("reported"),
            "Date Completed": _get("completed"),
            "Priority": _get("priority"),
            "What is wrong?": _get("problem"),
            "How do we get in?": _get("access"),
            "How did we do?": _get("feedback"),
            "Result": _get("result"),
            "Cost": _get("cost"),
        },
    )


def _partly_dates(path: Path, rows: list[Row]) -> None:
    # Two in five of the dates of completion are only a calendar week.
    def finished(row: Row) -> str:
        day = row["completed"]
        if int(row["id"]) % 5 < 2:
            return f"week {day.isocalendar().week}"
        return day.isoformat()

    _write(
        path,
        rows,
        {
            "Ticket No": _get("id"),
            "Site": _get("building"),
            "Logged": _get("reported"),
            "Done": finished,
            "Priority": _get("priority"),
            "Issue": _get("problem"),
            "Report": _get("work"),
            "Visit": _get("access"),
            "Cost": _get("cost"),
        },
    )


def _wide(path: Path, rows: list[Row]) -> None:
    extra = Dice("wide-extra")

    def code(prefix: str, high: int) -> Column:
        return lambda row: f"{prefix}{extra.number(1, high)}"

    def word(*options: str) -> Column:
        return lambda row: extra.pick(options)

    _write(
        path,
        rows,
        {
            "Batch": word("2026A", "2026B"),
            "Region": lambda r: REGIONS[r["building"][:2]],
            "Depot": _get("depot"),
            "Object": _get("building"),
            "Floor": code("", 9),
            "Unit": code("", 40),
            "Case": lambda r: f"C{r['id']}",
            "Channel": word("Phone", "Email", "App"),
            "Language": word("EN", "ES", "PL"),
            "Category": _get("kind"),
            "Asset": _get("asset"),
            "Asset Tag": _get("tag"),
            "Maker": word("Brand A", "Brand B", "Brand C", "Brand D"),
            "Model": code("MX", 60),
            "Installed": _us("installed"),
            "Last Inspection": _us("inspected"),
            "Warranty": word("yes", "no"),
            "Logged": _us("reported"),
            "Promised": _us("due"),
            "Finished": _us("completed"),
            "Invoiced": _us("invoiced"),
            "Class": lambda r: {
                "URGENT": "Emergency",
                "NORMAL": "Standard",
                "LOW": "Low",
            }[r["priority"]],
            "Risk": word("A", "B", "C"),
            "Safety Notice": lambda r: SAFETY_NOTICE,
            "Caller Statement": _get("problem"),
            "Entry Notes": _get("access"),
            "Planning Log": _get("planner"),
            "Visit Report": _get("work"),
            "Survey Comment": _get("feedback"),
            "Survey Score": code("", 5),
            "Technician": _get("technician"),
            "Team": word("North", "South", "Late"),
            "Van": code("V", 12),
            "Trips": code("", 3),
            "Time on Site": _get("hours"),
            "Drive Minutes": code("", 55),
            "Amt 1": _usd("labor"),
            "Amt 2": _usd("materials"),
            "Amt 3": _usd("cost"),
            "Cost Center": code("CC", 30),
            "Ledger": code("", 900),
            "Supplier": word("Supplier 1", "Supplier 2", "own stock"),
            "Invoice No": code("INV-", 99999),
            "Approval": word("auto", "manager", "owner"),
            "Photos": code("", 8),
            "Outcome": _get("result"),
            "Follow-up": word("yes", "no", "no"),
            "Contract": code("K-", 70),
            "Export": word("ok"),
        },
    )


class SampleFile(T.NamedTuple):
    """
    How one sample file is made.
    """

    write: T.Callable[[Path, list[Row]], None]
    seed: str
    n_rows: int = 40
    # Which text is the longest differs, or length alone would tell them apart.
    sentences: dict[str, tuple[int, int]] = {}

    def rows(self) -> list[Row]:
        """The requests in it, which are the truth about its columns."""
        return _requests(self.seed, self.n_rows, self.sentences)


#: Every sample file by its name.
FILES: dict[str, SampleFile] = {
    "01-clear-names.tsv": SampleFile(_clear_names, "clear"),
    "02-vague-names.tsv": SampleFile(
        _vague_names,
        "vague",
        sentences={"problem": (0, 2), "work": (2, 5), "feedback": (9, 13)},
    ),
    "03-misleading-names.tsv": SampleFile(
        _misleading_names,
        "misleading",
        sentences={"problem": (0, 3), "work": (3, 7), "planner": (9, 12)},
    ),
    "04-mixed-up-texts.tsv": SampleFile(_mixed_up_texts, "mixed"),
    "05-no-work-text.tsv": SampleFile(_no_work_text, "nowork"),
    "06-partly-dates.tsv": SampleFile(_partly_dates, "partly"),
    "07-wide.tsv": SampleFile(
        _wide,
        "wide",
        n_rows=80,
        sentences={"work": (0, 3), "access": (8, 12), "planner": (9, 12)},
    ),
}


def make_files(folder: Path = DATA_DIR) -> list[Path]:
    """
    Write every sample file into a folder.
    """
    folder.mkdir(parents=True, exist_ok=True)
    for name, sample in FILES.items():
        sample.write(folder / name, sample.rows())
    return [folder / name for name in FILES]


if __name__ == "__main__":
    for written in make_files():
        print(written.name)
