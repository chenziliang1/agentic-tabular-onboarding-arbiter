"""
Sentences of the tool rental files, all made up. ``{n}`` is a number that
differs from row to row.

What the customer says when the machine comes back and what the yard finds on it
are the two texts the schema wants. The others are near them on purpose: what
the workshop did later is also about the machine, and a review of the shop is
also written by the customer.
"""

#: Per category: its machines and about how many kilograms they weigh, what
#: customers say, what the yard finds.
MACHINES: dict[str, tuple[dict[str, int], list[str], list[str]]] = {
    "CUTTING": (
        {"Floor saw 14 in": 65, "Tile saw 10 in": 32},
        [
            "We cut about {n} feet of old concrete for a drain and after that the blade wandered to the left.",
            "The saw bogged down every time I pushed it, even when I only took half an inch at a time.",
            "Water stopped coming out on the second day, so I had my nephew hold a garden hose next to the blade.",
            "There was already a chip in the guard when I got it, I should have said so at the counter.",
            "It cut the patio slabs fine, but I smelled burning rubber toward the end.",
            "I hit a piece of rebar I did not know was there and it jumped pretty hard.",
        ],
        [
            "Blade worn down to the core on one side, {n} segments missing.",
            "Drive belt glazed and stretched, slips by hand.",
            "Water line clogged with slurry from the tank to the spray bar.",
            "Guard bent on the left, two new scrapes down to the bare metal.",
            "Cut depth lever stiff, dried concrete in the rack.",
            "Engine cover packed with dust, air filter black.",
        ],
    ),
    "DRILLING": (
        {"Rotary hammer 2 in": 11, "Core drill rig": 48},
        [
            "It drilled the first {n} holes like butter and then it only spun without hammering.",
            "We anchored a steel post in the garage floor, nothing heavier than that.",
            "The chuck let go of the bit twice while I was standing on a ladder, which scared me.",
            "My partner dropped it once from knee height, but it kept on running.",
            "I used my own grease on the bit because there was none in the case.",
            "The cord got warm, so I let it rest after every few holes.",
        ],
        [
            "Hammer mechanism dead, turns freely but no impact against the block.",
            "Chuck sleeve worn, bit falls out with a light pull.",
            "Crack in the housing next to the side handle, about {n} mm long.",
            "Cord insulation cut near the plug, copper showing.",
            "Case complete except for the depth stop.",
            "Carbon dust around the brush caps, brushes near the end.",
        ],
    ),
    "LIFTING": (
        {"Scissor lift 19 ft": 1230, "Material hoist": 160},
        [
            "We painted a gym ceiling with it and went up and down maybe {n} times a day.",
            "On Thursday it would not come down until we pulled the emergency handle.",
            "The battery gauge said full in the morning and was red again before lunch.",
            "It leaves a trail of oil on the floor, we had to put cardboard under it.",
            "One of the guys drove over a curb with it and since then it pulls to the right.",
            "The gate at the platform does not close by itself any more.",
        ],
        [
            "Hydraulic oil on the base frame, seeping from the lift cylinder.",
            "Batteries at {n} percent after a full night on the charger.",
            "Front right tire chunked, rim has touched the ground.",
            "Platform gate spring missing, latch does not catch.",
            "Paint overspray on the rails and on the control box.",
            "Emergency lowering handle pulled out and not reset.",
        ],
    ),
    "EARTHMOVING": (
        {"Mini excavator 1.7 t": 1700, "Plate compactor": 90},
        [
            "We dug a trench for a water line, {n} yards long, and the ground was mostly clay.",
            "One track came off on the slope and we put it back on with a pry bar.",
            "The bucket does not curl all the way since we pulled out that tree stump.",
            "It started hard every morning, I had to try four or five times.",
            "I washed it as well as I could, but we have no pressure washer on the site.",
            "A hose started to sweat on the last day, so I wrapped a rag around it.",
        ],
        [
            "Left track loose, {n} cleats torn.",
            "Bucket pin bent, curl stops about a hand short of the end.",
            "Auxiliary hose wet at the crimp, a rag tied around it.",
            "Undercarriage full of clay, rollers not visible.",
            "Two bucket teeth gone, the others worn round.",
            "Seat torn, otherwise the cab is clean.",
        ],
    ),
    "POWER": (
        {"Generator 6 kW": 95, "Air compressor 185 cfm": 980},
        [
            "It ran our food stand for {n} hours and the lights flickered whenever the fridge came on.",
            "The thing shut itself off around noon each day, I think it got too hot in the sun.",
            "I filled it with regular gas, the sticker was half gone and I could not read the rest.",
            "It is a lot louder than the one I had last year, the neighbors complained.",
            "One of the outlets had no power from the start, so we used the other.",
            "The pull cord snapped, my brother tied a knot in it and that held.",
        ],
        [
            "Puts out {n} volts under load, regulator drifting.",
            "Oil level below the mark, oil thin and dark.",
            "Left outlet dead, breaker tripped and burnt around the edge.",
            "Starter rope knotted, handle replaced with a piece of wood.",
            "Cooling fins full of dry grass.",
            "Fuel smells stale, water at the bottom of the tank.",
        ],
    ),
    "CLEANING": (
        {"Pressure washer 4000 psi": 45, "Carpet extractor": 38},
        [
            "I did the driveway and {n} windows with it and the pressure dropped a little more every hour.",
            "The hose popped off the gun and sprayed half of the garage.",
            "It worked great on the stairs, only the last room stayed wet for two days.",
            "Soap did not come through, so I put it on with a brush instead.",
            "There was sand in it when I opened the filter, and that was not from us.",
            "I forgot it outside over night and it might have frozen a bit.",
        ],
        [
            "Pump head cracked, water runs out at {n} psi.",
            "Quick connector on the gun worn, hose comes off under pressure.",
            "Inlet screen full of sand.",
            "Soap injector stuck shut with dried detergent.",
            "Recovery tank not emptied, smells, hair in the float valve.",
            "Wand straight, all four nozzles there.",
        ],
    ),
}

#: What any customer may add.
CUSTOMER_LINES = [
    "I only used it on the weekend, the rest of the time it stood in my garage.",
    "Nobody showed me how to start it, I found a video in the end.",
    "We were {n} people on the job and everyone had a go with it.",
    "It did what I needed, but I would not call it in good shape.",
    "I did not open anything and did not take any part off.",
    "To be honest the manual was no help, it was for another model.",
    "I am not going to pay for something that was broken before.",
    "If there is a scratch on the side, that happened when we loaded it into the truck.",
    "I had to borrow an extension cord from next door to get it going.",
    "My back still hurts from getting it up the stairs, that thing is heavy.",
    "It rained most of the time, so it got wet, there was no way around it.",
    "I told your guy on the phone about it on the second day already.",
    "We stopped using it once it made that noise.",
    "Other than that I have no complaints about the machine.",
]

#: What any check in the yard may add.
YARD_LINES = [
    "Hour meter reads {n} more than at handover.",
    "Serial plate readable, matches the sheet.",
    "Went through the list of accessories with the customer.",
    "One safety sticker missing, the others readable.",
    "Started on the second try, idles rough.",
    "Came back dirty, hosed off before the check.",
    "Took {n} photos of the damage before moving it.",
    "Dent in the frame, older than this rental, already on the last sheet.",
    "No leaks after ten minutes of running.",
    "Put a red tag on it and parked it in row {n}.",
    "Tank about half full.",
    "Key and spare key both on the ring.",
    "Straps and wheels in order.",
    "Checked together with the second shift, same result.",
]

#: How to find the place the machine goes to.
DIRECTION_LINES = [
    "Enter from the back, the front gate is for pedestrians only.",
    "Ring the bell marked {n} and wait for the caretaker.",
    "The road to the site is gravel, do not come with the long trailer.",
    "Unload on the left side of the barn, the right side is soft ground.",
    "Call the foreman half an hour before arrival.",
    "Low bridge on the north road, clearance is 11 ft.",
    "Parking on the street is not allowed between 7 and 9 in the morning.",
    "There is a dog in the yard, honk and stay in the truck.",
    "The gate code is on the work order, do not give it to anyone.",
    "Follow the orange signs to lot {n}.",
    "The elevator takes 900 lb, take off the attachments first.",
    "Leave it under the roof next to the containers and take a photo.",
    "Somebody is there from six in the morning, earlier makes no sense.",
    "If nobody opens, go to the office on the second floor.",
]

#: What the mechanics did to the machine after the check.
WORKSHOP_LINES = [
    "Ordered the part from the manufacturer, {n} days lead time.",
    "Replaced the filter, the spark plug, and the oil.",
    "Welded the bracket and painted it, has to dry until tomorrow.",
    "Fitted a new seal kit, pressure holds now.",
    "Swapped in the cord from the spare parts unit.",
    "Cleaned the carburetor in the bath and set the idle to {n} rpm.",
    "Test run for one hour under load, passed.",
    "Put on new tires, old ones went to recycling.",
    "Removed the red tag and put it back on the rental line.",
    "Booked {n} minutes of labor on the job.",
    "Warranty claim sent with photos.",
    "Greased all points from the chart, adjusted the belt.",
    "Not worth fixing, send it to the auction in spring.",
    "Calibrated the gauge, new sticker is on.",
]

#: What customers write about the shop, long after the rental.
REVIEW_LINES = [
    "Waited {n} minutes in line on a Saturday with only one person at the counter.",
    "The man at the desk was patient and explained the contract line by line.",
    "Prices went up since last year, but they are still lower than the chain store.",
    "Parking in front of the shop is a nightmare.",
    "The website said it was in stock and then it was not.",
    "I would rent here again and I told my neighbors so.",
    "Booking on the phone took two minutes, that is how it should be.",
    "Got the deposit back within {n} days without asking.",
    "They should open earlier, contractors start at six.",
    "The coffee is free and surprisingly good.",
    "Nobody answers the phone after four in the afternoon.",
    "Very friendly delivery driver, he even helped my father.",
    "The invoice came to the wrong address twice.",
    "Five stars for the team, three for the opening hours.",
]

#: Remarks of the sales team about the account.
SALES_LINES = [
    "Asked for a quote for {n} units in the spring, follow up in January.",
    "Wants to be billed once a month instead of per rental.",
    "Changed the contact person, the old one has left the company.",
    "Compares us with two competitors, mainly on price.",
    "Credit limit raised after the talk with accounting.",
    "Could use a service contract, send the brochure.",
    "Signed the frame contract, {n} percent off the list price.",
    "Does mostly roofing, not interested in excavators.",
    "Left a message, no answer so far.",
    "Invited to the demo day in the yard.",
    "Second reminder for the open balance went out.",
    "Was referred by another customer, give both the bonus.",
    "Moves to a new office next quarter, update the address.",
    "Asked whether we deliver across the state line, we do not.",
]

#: The same text in every row of a file.
TERMS = (
    "The renter returns the machine clean and with a full tank. Damage is reported "
    "on the day it happens. The machine may not be lent to others, and it may not be "
    "taken out of the state without written consent. The renter is liable for loss and "
    "theft up to the replacement value unless the protection plan was bought. Repairs "
    "are done by the shop alone. The rental ends when the machine is checked in."
)
