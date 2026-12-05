"""Natural, non-sales email content for mailbox warmup.

Warmup emails must read like ordinary business correspondence between
colleagues: no links, no images, no pitch, no tracking pixels. Everything is
assembled from small interchangeable parts ({a|b|c} spintax), so thousands of
different messages come out with no AI cost.
"""
import random
import re

_SPIN = re.compile(r"\{([^{}]*)\}")


def spin(text: str, rng: random.Random = random) -> str:
    """Resolves {a|b|c} choices, innermost first."""
    while True:
        new = _SPIN.sub(lambda m: rng.choice(m.group(1).split("|")), text)
        if new == text:
            return new
        text = new


SUBJECTS = [
    "{Quick|Small|Short} question about {next week|the schedule|Thursday|the plan}",
    "{Notes|Follow-up|Recap} from {our call|today|this morning|yesterday}",
    "{Catching up|Checking in} on {the project|the timeline|last week's update}",
    "{Thoughts|Your thoughts} on the {draft|proposal|outline|summary}?",
    "{Re-scheduling|Moving} our {catch-up|sync|meeting} {to next week|to Friday|by a day}",
    "{Thanks|Thank you} for {the update|your help|sending that over|the quick reply}",
    "{Following up|Circling back} on {the document|the numbers|our discussion}",
    "{Planning|Agenda} for {Monday|the next session|the quarter|next month}",
    "{Small|Quick} update on {the timeline|my side|the review}",
    "{Lunch|Coffee} {next week|on Thursday|sometime soon}?",
    "{Can you|Could you} {take a look|review this|check this} when you get a chance",
    "{Ideas|Suggestions} for the {workshop|offsite|team session}",
    "{Feedback|A few notes} on {the deck|the plan|the outline}",
    "{Update|Status} on {the report|the review|the handover}",
    "{Question|Clarification} about {the budget|the scope|the dates}",
    "{Happy|Good} {Monday|Friday|week}{!|}",
    "{Confirming|Just confirming} {the time|our call|the details}",
    "{Next steps|Action items} from {the meeting|our chat|today}",
]

OPENERS = [
    "{Hope|I hope} {your week is going well|you had a good weekend|things are going well on your side|all is well}.",
    "{Thanks|Thank you} for {getting back to me so quickly|the update earlier|your note yesterday|taking the time to look at this}.",
    "{Quick|Short} note {from my side|before I forget|while I have it in front of me}.",
    "{It was good|Great} {catching up|talking} {earlier|yesterday|this week}.",
    "{Just following up|Following up} on {what we discussed|our last conversation|my previous note}.",
]

BODIES = [
    "I went through the {draft|outline|notes} again and {it looks good overall|most of it makes sense|I only have a couple of small comments}. "
    "{Could we|Can we} {go over|talk through} the {second part|last section|timeline} {when we next speak|on our next call|later this week}?",
    "{I've moved|I moved} our {catch-up|sync|meeting} to {Thursday afternoon|Friday morning|next Tuesday} since {a couple of people|the team|I} "
    "{had a clash|couldn't make the original time|needed a bit more time}. {Let me know if that doesn't work for you.|Shout if that's a problem.}",
    "{The numbers|The figures|The updated estimates} {came in|are in} and {they look reasonable|they're roughly what we expected|there are no big surprises}. "
    "{I'll put together|I'll write up} a {short summary|quick recap|one-pager} {by tomorrow|before the weekend|early next week}.",
    "{Do you have|Would you have} {ten minutes|a few minutes|a short slot} {this week|tomorrow|on Thursday} to {go over|look at|talk through} "
    "the {next steps|open points|plan}? {Nothing urgent.|No rush at all.|Whenever suits you.}",
    "{I spoke with|I checked with} {the team|a couple of colleagues|finance} and {we're fine with|everyone is happy with|we can go ahead with} "
    "the {proposed dates|current plan|second option}. {I'll confirm in writing|I'll send the details} {shortly|later today|tomorrow}.",
    "{Thanks again|Thank you again} for {the introduction|your help with this|sharing your notes}. "
    "{It really helped|It made things much clearer|It saved us a lot of back and forth}.",
    "{Before I put anything together,|Quick check before I start,|Before I go further,} {I wanted to|I'd like to} {check|confirm} "
    "{whether the scope is still the same|that we're still on for the original timeline|who else should be involved}.",
    "{Following our call|After our chat}, {I've updated|I updated} the {plan|timeline|task list} with the {changes|points} we agreed on. "
    "{The main change is|The only real change is} {the review date|the order of the first two steps|who owns the follow-up}.",
    "{We're planning|I'm planning} a {short|quick} {team session|workshop|review} {next month|in a couple of weeks|before the quarter ends}. "
    "{Any topics you'd like to cover?|Is there anything you'd want on the agenda?|Happy to hear any ideas.}",
    "{I'll be|I'm going to be} {out of office|travelling|offline} {on Friday|next Monday|for a couple of days next week}, "
    "so {if anything comes up|if you need something} {before then|in the meantime}, {just let me know|send it over} {today or tomorrow|by Thursday}.",
    "{Just a heads-up|A quick heads-up} that the {report|review|handover} {is running a day late|will be ready on Thursday|is nearly done}. "
    "{Nothing to worry about.|Everything else is on track.|I'll keep you posted.}",
    "{Would you be open to|How about} {lunch|a coffee|a quick catch-up} {next week|on Wednesday|sometime soon}? "
    "{It's been a while.|Would be good to catch up properly.|My treat this time.}",
]

CLOSERS = [
    "{Thanks|Thanks a lot|Many thanks}{!|.}",
    "{Talk soon|Speak soon|Chat soon}.",
    "{Let me know what you think|Let me know your thoughts|Any thoughts welcome}.",
    "{Have a good|Enjoy the rest of the} {day|week|afternoon}.",
    "{Appreciate it|Much appreciated}.",
]

REPLIES = [
    "{Thanks|Thank you}{, that works for me|, sounds good|, all clear}. {I'll take a look|I'll check it} {today|this afternoon|tomorrow morning}.",
    "{Sounds good|Works for me|Perfect}. {See you then|Speak then|Talk then}.",
    "{Got it|Noted}, {thanks for the update|thanks for letting me know}. {No changes from my side.|All good here.}",
    "{Thanks for sending this|Thanks for this}. {I'll go through it|I'll read it properly} and {get back to you|come back with comments} {by Thursday|later this week|tomorrow}.",
    "{That's great|Great news}, {thanks|thank you}! {Let me know if you need anything from me.|Happy to help with the next part.}",
    "{Yes|Sure}, {Thursday|Friday|next week} {works|is fine|suits me}. {I'll send an invite.|Just send over a time.}",
    "{Thanks|Thank you}, {makes sense|that's clear}. {One small question:|Quick question:} {is the deadline still the same|should I loop in anyone else}?",
    "{Appreciate the heads-up|Thanks for the heads-up}. {No problem at all.|That's completely fine.}",
    "{Good point|Fair point}. {Let's discuss it|We can cover it} {on our next call|when we speak}.",
    "{Lunch sounds great|Coffee sounds good}! {Wednesday works for me.|I'm free most of next week.}",
]

# Replies that fit what the email was about (picked by topic, see topic_of()).
TOPIC_REPLIES = {
    "schedule": [
        "{Thursday|Friday|Tuesday} {works|is fine|suits me}{ for me|}. {Shall we say|How about} {3pm|11am|2:30} {my time|}? {I'll send an invite.|Send over a time if that doesn't work.}",
        "{Thanks for moving it|Thanks for sorting the time}. {The new slot works|That works much better} for me. {See you then.|Talk then.}",
        "{Sure|Yes}, {let's do that|happy to}. {I'm free most of next week|My calendar is fairly open on Thursday} {so pick whatever suits you|so just send a time}.",
    ],
    "review": [
        "{Thanks for sending this|Thanks for this}. {I'll go through it|I'll read it properly} {this afternoon|tomorrow morning|by Thursday} and {send my comments|get back to you}.",
        "{Had a quick look|Skimmed it}, {it looks good|it reads well} so far. {I have two small notes on the second part, I'll add them to the doc|One small question on the timeline, I'll send it over later}.",
        "{Great|Thanks}, {I'll review it|I'll take a look} {today|later this week}. {Is there a deadline|When do you need it back} {on this|by}?",
    ],
    "lunch": [
        "{Lunch sounds great|Coffee sounds good}! {Wednesday works for me.|I'm free on Thursday.} {Same place as last time?|Any place you'd suggest?}",
        "{Yes|Definitely}, {it's been too long|would be good to catch up}. {How about next Tuesday?|Does Friday work?}",
    ],
    "thanks": [
        "{You're welcome|No problem at all|Happy to help}! {Let me know if you need anything else.|Glad it was useful.}",
        "{Anytime|My pleasure}. {Shout if anything else comes up.|Hope the rest goes smoothly.}",
    ],
    "update": [
        "{Thanks for the update|Thanks for letting me know|Appreciate the heads-up}. {No changes from my side.|All good here.|That works for us.}",
        "{Got it|Noted}, {thanks|thank you}. {Keep me posted|Let me know} {if anything changes|how it goes}.",
        "{Good to hear|Sounds good}. {I'll update the team.|I'll pass it on.} {Thanks for keeping me in the loop.|Talk soon.}",
    ],
    "question": [
        "{Good question|Fair question}. {I think the original plan still stands|As far as I know nothing has changed}, {but I'll double check|but let me confirm} {and come back to you|today}.",
        "{Yes|I think so}, {that should be fine|that works}. {I'll confirm by tomorrow.|Let me check with the team just to be sure.}",
    ],
}
FOLLOWUPS = [   # when the thread keeps going
    "{Perfect|Great}, {thanks|thank you}! {Talk soon.|Speak then.}",
    "{Sounds good|Works for me}. {I'll put it in the calendar.|I'll keep an eye out for it.}",
    "{Thanks|Cheers}, {that helps|that's clear}. {Have a good rest of the week.|Enjoy your day.}",
    "{Great, thanks for confirming|Thanks for confirming}. {Speak soon.|Talk then.}",
]
_TOPIC_WORDS = [("thanks", ("thank you for", "thanks again", "thanks for the introduction")),
                ("lunch", ("lunch", "coffee")), ("schedule", ("schedule", "meeting", "catch-up", "sync", "call", "slot", "moved", "invite", "time")),
                ("review", ("draft", "review", "outline", "deck", "document", "notes", "summary", "proposal", "plan")),
                ("question", ("question", "could you", "can you", "would you", "?")),
                ("update", ("update", "heads-up", "numbers", "report", "figures"))]


def topic_of(text: str) -> str:
    low = (text or "").lower()
    for topic, words in _TOPIC_WORDS:
        if any(w in low for w in words):
            return topic
    return "update"


GREETINGS = ["Hi {first},", "Hello {first},", "Hey {first},", "{first},", "Hi {first}!"]


def _first(name: str) -> str:
    return ((name or "").strip().split() or ["there"])[0]


def new_message(sender_name: str, recipient_name: str, tag: str, rng: random.Random = random) -> dict:
    """{subject, body} of a fresh warmup email."""
    paras = [spin(rng.choice(OPENERS), rng), spin(rng.choice(BODIES), rng)]
    if rng.random() < 0.35:
        paras.append(spin(rng.choice(BODIES), rng))
    paras.append(spin(rng.choice(CLOSERS), rng))
    greeting = rng.choice(GREETINGS).replace("{first}", _first(recipient_name))
    body = greeting + "\n\n" + "\n\n".join(paras) + "\n\n" + _first(sender_name) + "\n\n" + tag
    return {"subject": spin(rng.choice(SUBJECTS), rng), "body": body}


def reply_message(sender_name: str, recipient_name: str, tag: str, rng: random.Random = random,
                  original_text: str = "", depth: int = 1) -> str:
    """A reply that fits the email it answers (scheduling -> a time, a draft -> 'I'll review it'),
    shorter and more casual further down the thread, like real people write."""
    if depth >= 2:
        line = spin(rng.choice(FOLLOWUPS), rng)
    else:
        line = spin(rng.choice(TOPIC_REPLIES.get(topic_of(original_text)) or REPLIES), rng)
    greeting = "" if depth >= 2 and rng.random() < 0.6 else rng.choice(GREETINGS).replace("{first}", _first(recipient_name)) + "\n\n"
    return greeting + line + "\n\n" + _first(sender_name) + "\n\n" + tag


TAG_WORDS = ("amber", "birch", "cedar", "delta", "ember", "fjord", "garnet", "harbor", "iris", "juniper", "kestrel",
             "lagoon", "maple", "nimbus", "onyx", "pebble", "quartz", "raven", "sierra", "tundra", "umber", "velvet",
             "willow", "yarrow", "zephyr", "lemur", "otter", "falcon", "meadow", "comet")


def new_tag() -> str:
    """Two random words, unique enough to find warmup mail by searching for them."""
    rng = random.SystemRandom()
    a, b = rng.sample(TAG_WORDS, 2)
    return f"{a} {b} {rng.randint(10, 99)}"


# ---------------------------------------------------------------------------
# Conversation scenarios: one topic per thread, every message moves it along.
# depth 0 = first email, 1..4 = replies (5 messages max). {other} is the person
# being written to.
# ---------------------------------------------------------------------------
SCENARIOS = {
    "reschedule": {
        "subject": ["{Moving|Rescheduling} our {Thursday|Friday} {catch-up|sync|call}", "Can we move {Thursday|Friday}?"],
        "steps": [
            ["Something came up on my side. Could we move our {catch-up|sync|call} from {Thursday|Friday} to {next Tuesday|Wednesday afternoon}? "
             "{Same time works for me if it does for you.|Any time after 2pm works for me.}",
             "{Would it be okay to|Could we} push our {catch-up|call} to {early next week|Wednesday}? {I'm stuck in back-to-back meetings that day.|I've got a deadline that day.}"],
            ["{Sure, no problem.|Of course, that's fine.} {Tuesday|Wednesday} works for me. {Shall we say 3pm?|How about 2:30?}",
             "{No worries at all.|That's completely fine.} {Wednesday afternoon|Tuesday} suits me better anyway. {Does 3pm work?|Is 11am too early?}"],
            ["{3pm is perfect|That time works}, {I'll send|I've sent} {a new invite|the updated invite}. {Should we keep the same agenda?|Anything you'd like to add to the agenda?}"],
            ["{Same agenda is fine.|Let's keep it as is.} {Maybe we can also spend five minutes on|I'd also like a quick word about} {the timeline|next month's plan|the budget}."],
            ["{Good idea, added.|Noted, I'll add it.} {Talk then.|See you then.}", "{Perfect, see you then.|Great, speak then.}"],
        ],
    },
    "review": {
        "subject": ["{Draft|Outline} for {your review|review}", "Could you take a look at the {draft|outline}?"],
        "steps": [   # 0 author, 1 reviewer, 2 author, 3 reviewer, 4 author
            ["I've put together a first {draft|version} of the {proposal|summary|plan} we talked about. Could you take a look when you get a chance? "
             "{No rush, end of week is fine.|Mostly interested in whether the structure works.}"],
            ["{Went through it.|Had a look this morning.} {Overall it reads well.|The structure works.} {Two small notes: the intro could be shorter, and the "
             "timeline section needs dates.|My only comment is that the second section feels a bit long.}"],
            ["{Great feedback, thank you.|Thanks, that's really helpful.} I'll {tighten that up|make those changes} and send an updated version {by Friday|tomorrow}."],
            ["{Sounds good.|Perfect.} {Once that's in, I think we're ready to share it with the team.|Happy to sign off once the dates are in.}"],
            ["{Great, I'll send it over shortly.|Will do. Thanks again for the quick review!}"],
        ],
    },
    "lunch": {
        "subject": ["{Lunch|Coffee} {next week|on Thursday}?", "{Catching up|Long time} over {lunch|coffee}?"],
        "steps": [
            ["{It's been a while since we caught up properly.|We keep saying we should catch up.} {Are you free for lunch|Fancy a coffee} {next week|on Thursday}?"],
            ["{Would love to!|Yes, good idea.} {Thursday|Wednesday} works for me. {Same place as last time?|Any place you'd suggest?}"],
            ["{Same place works.|Let's try the new place near the office.} {Shall we say 12:30?|Is 1pm okay?}"],
            ["{12:30 is perfect.|1pm works.} {I'll book a table.|I'll put it in my calendar.}"],
            ["{Great, see you there!|Looking forward to it.}"],
        ],
    },
    "update": {
        "subject": ["{Quick|Small} update on {the project|the timeline|the rollout}", "{Status|Update}: {the report|the review|the handover}"],
        "steps": [
            ["{Quick update from my side:|Just a heads-up:} the {report|review|handover} is {running a day late|nearly done|on track}. "
             "{I'll have it ready by Thursday.|Everything else is on schedule.}"],
            ["{Thanks for the update.|Thanks for letting me know.} {Thursday is fine.|No problem.} {Is there anything you need from me?|Shout if you need a hand.}"],
            ["{Actually yes,|One thing,} could you {send me last month's numbers|confirm the final dates|check the contact list}? {That's the last missing piece.|Then I can wrap it up.}"],
            ["{Sure, I'll send them over|Will do, sending it} {this afternoon|in a bit}."],
            ["{Got it, thanks!|Received, thank you.} {I'll finish it up today.|All set now.}"],
        ],
    },
    "question": {
        "subject": ["{Quick|Small} question", "Question before I start", "{Quick|Small} question about the plan"],
        "steps": [
            ["{Quick question:|Small question for you:} is the {deadline|scope|budget} for the {Q4 plan|project|review} still the same as we discussed, "
             "or has anything changed since our last call?"],
            ["{As far as I know|I believe} nothing has changed. {Let me double check with the team|I'll confirm with finance} and {come back to you today|get back to you}."],
            ["{Thanks, appreciate it.|Thank you.} {No rush, tomorrow is fine.|I just want to make sure we're aligned before I start.}"],
            ["{Confirmed|Checked}: {everything is the same as before|same deadline, same scope}. {You're good to go.|Go ahead.}"],
            ["{Perfect, thanks for checking!|Great, starting on it now.}"],
        ],
    },
    "thanks": {
        "subject": ["{Thank you|Thanks again}", "{Thanks|Thank you} for {yesterday|this week}"],
        "steps": [
            ["{Thanks again for|Thank you for} {the introduction|your help with the setup|running the session} {yesterday|this week}. "
             "{It really helped.|It saved us a lot of back and forth.}"],
            ["{You're welcome!|My pleasure.} {How did the follow-up go?|Did you manage to sort out the next steps?}"],
            ["{Really well, thanks.|Good, thanks for asking.} {We've set up a call next week.|We agreed on the next steps already.} {I'll keep you posted.|I'll let you know how it goes.}"],
            ["{Great to hear!|Glad it worked out.} {Let me know if you need anything else.|Happy to help again anytime.}"],
            ["{Will do, thanks!|Thanks, appreciate it.}"],
        ],
    },
}
# ---------------------------------------------------------------------------
# More conversations (2026-11-26): 6 topics and one tag line on every email made the
# network easy to fingerprint (12,225 threads a week shared 177 subjects). Every topic
# below takes the details of the conversation -- which project, document, day, colleague
# -- from %tokens%, picked once per thread (seeded by the thread id), so the subject and
# every reply in a thread talk about the same thing while different threads don't repeat.
# ---------------------------------------------------------------------------

FILL = {
    "project": ["the Q1 roadmap", "the website refresh", "the vendor onboarding", "the office move", "the annual report",
                "the CRM migration", "the client workshop", "the hiring plan", "the training calendar", "the budget review",
                "the partner newsletter", "the data cleanup", "the product launch", "the audit prep", "the March event",
                "the pricing update", "the onboarding guide", "the quarterly review", "the supplier contracts", "the team offsite",
                "the new intranet page", "the customer survey", "the year-end close", "the trade show", "the brand guidelines",
                "the security review", "the support handbook", "the policy update", "the reporting dashboard", "the case study",
                "the webinar", "the internal wiki", "the sales kit", "the Q2 targets", "the procurement process",
                "the renewal list", "the press release", "the holiday schedule", "the office refurbishment", "the leadership update"],
    "doc": ["the deck", "the one-pager", "the contract draft", "the spreadsheet", "the meeting notes", "the brief",
            "the agenda", "the proposal", "the checklist", "the FAQ", "the slides", "the summary", "the timeline",
            "the cost estimate", "the project plan", "the minutes", "the report draft", "the shortlist"],
    "day": ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday"],
    "day2": ["Tuesday", "Wednesday", "Thursday", "Friday", "Monday"],
    "time": ["10am", "10:30", "11am", "11:30", "noon", "2pm", "2:30", "3pm", "3:30", "4pm", "4:30"],
    "person": ["Priya", "Rahul", "Mark", "Sarah", "Neha", "Tom", "Ana", "David", "Kiran", "Laura", "Arjun", "Emma",
               "Vikram", "Sophie", "Rohan", "James", "Meera", "Daniel", "Aisha", "Chris", "Pooja", "Lucas"],
    "team": ["finance", "marketing", "the ops team", "legal", "the design team", "IT", "HR", "procurement",
             "the support team", "the leadership team", "the product team", "admin"],
    "place": ["the café downstairs", "the new Italian place", "the usual place", "the place near the station",
              "that sandwich shop on the corner", "the canteen", "the Thai place", "the coffee shop across the road"],
    "month": ["January", "February", "March", "April", "May", "June", "July", "August", "September", "October",
              "November", "December"],
    "count": ["two", "three", "a couple of", "a few", "four"],
}
_TOKEN = re.compile(r"%(\w+)%")


def fill(text: str, seed: str = "") -> str:
    """%project% etc. -> the thread's own choices (same seed, same choices, all thread long)."""
    picks: dict = {}
    rng = random.Random(seed) if seed else random

    def one(m):
        key = m.group(1)
        if key not in FILL:
            return m.group(0)
        if key not in picks:
            picks[key] = rng.choice(FILL[key])
        return picks[key]
    # pick in a fixed order so a token's value doesn't depend on which text asks first
    if seed:
        for key in sorted(FILL):
            picks[key] = rng.choice(FILL[key])
        if picks.get("day2") == picks.get("day"):
            picks["day2"] = FILL["day2"][(FILL["day2"].index(picks["day2"]) + 1) % len(FILL["day2"])]
    return _TOKEN.sub(one, text or "")


SCENARIOS.update({
    "project_status": {
        "subject": ["{Where are we on|Status of|Quick check on} %project%?", "%project% - {status|where things stand}",
                    "{Update|Progress} on %project%"],
        "steps": [["{Could you give me a quick update on|Where are we with|How is it going with} %project%? "
                   "{%team% asked me this morning.|I have a call about it on %day%.|Just want to make sure nothing is stuck.}"],
                  ["{Mostly on track.|Good progress this week.} {We're waiting on one thing from %team%,|The only open item is a sign-off from %team%,} "
                   "{otherwise we should be done by %day2%.|after that it's a day or two of work.}"],
                  ["{Great, thanks.|Good to hear.} {Do you want me to chase %team%?|Shall I nudge %team% for you?}"],
                  ["{That would help, thank you.|Yes please, if you don't mind.} {%person% is the right contact there.|I think %person% has it now.}"],
                  ["{Done, I've sent %person% a note.|Will do this afternoon.}"]],
    },
    "doc_share": {
        "subject": ["%doc% {for %project%|we discussed}", "{Sending|Sharing} %doc%", "{Here's|Attached link to} %doc% for %day%"],
        "steps": [["{As promised, here's|Sharing} %doc% for %project%. {I've kept it short.|It's still rough in places.} "
                   "{Let me know if anything is missing.|Comments welcome before %day%.}"],
                  ["{Thanks, got it.|Thanks for sending.} {I'll read it properly tonight.|I'll go through it before %day%.} "
                   "{Is the section on costs final?|Should I share it with %team% yet?}"],
                  ["{Not final yet, still waiting on numbers.|Please hold off sharing for now,} {I'll confirm by %day2%.|a couple of figures will change.}"],
                  ["{No problem, I'll wait.|Makes sense.} {Ping me when it's ready.|Talk on %day2% then.}"],
                  ["{Will do.|Thanks!}"]],
    },
    "intro": {
        "subject": ["{Intro|Introduction}: %person%", "{Meet|Connecting you with} %person%", "{You two should talk|Quick intro}"],
        "steps": [["{I wanted to introduce you to|Connecting you with} %person% from %team%. {%person% is working on %project% and|They're looking at %project% and} "
                   "{I think you'd have a lot to talk about.|could use your input.} {I'll let you two take it from here.|Hope this is useful.}"],
                  ["{Thanks for the intro!|Thank you for connecting us.} {Happy to help.|Would be good to compare notes.} "
                   "{I'll reach out to %person% this week.|Are mornings better for %person%?}"],
                  ["{Mornings are best, %day2% is usually free.|I think %day2% would work.} {Thanks for picking this up.|Appreciate it.}"],
                  ["{Perfect, I'll set something up.|Great, I'll send an invite.}"]],
    },
    "invite": {
        "subject": ["{Invite|Calendar invite}: %project% {sync|catch-up}", "{Setting up|Booking} a {call|meeting} about %project%",
                    "{%day%|%day2%} {%time%|afternoon}?"],
        "steps": [["{I'd like to set up|Can we book} {half an hour|a short call|a quick meeting} about %project%. {Does %day% at %time% work?|Are you free %day% around %time%?}"],
                  ["{%day% is tricky for me.|I'm out most of %day%.} {Could we do %day2% instead?|How about %day2%, same time?}"],
                  ["{%day2% works.|Sure, %day2% it is.} {I'll move the invite.|Invite updated.} {I'll add %person% too.|Shall I include %person%?}"],
                  ["{Yes, good idea to add %person%.|Sounds good.} {See you then.|Talk on %day2%.}"],
                  ["{Done, see you then!|Great, all set.}"]],
    },
    "numbers": {
        "subject": ["{Numbers|Figures} for %month%", "%month% {numbers|figures|report}", "{Quick question on|Checking} the %month% figures"],
        "steps": [["{The %month% numbers are in.|I've pulled together the %month% figures.} {Mostly in line with last month,|Slightly up overall,} "
                   "{with one or two things I'd like to check with you.|nothing unusual.} {Do you have ten minutes this week?|Can you take a quick look?}"],
                  ["{Thanks for pulling these together.|Thanks, these look good.} {Which ones look off to you?|What did you want to check?}"],
                  ["{Mainly the travel costs, they look high.|Just the line for %team%, it looks like it was counted twice.} {Could be a timing thing.|Might be nothing.}"],
                  ["{I think that's timing, a few invoices came in late.|Good catch, I'll check with %team%.} {I'll confirm by %day2%.|Let me look into it.}"],
                  ["{Thanks, no rush.|Great, appreciate it.}"]],
    },
    "vendor": {
        "subject": ["{Quote|Quotes} from the {supplier|vendor}", "{Supplier|Vendor} {shortlist|options} for %project%",
                    "{Which vendor|Supplier choice} for %project%?"],
        "steps": [["{We got %count% quotes back for %project%.|The vendor quotes for %project% are in.} {Prices are close,|They're quite different,} "
                   "{so it probably comes down to timing.|so I'd like a second opinion.}"],
                  ["{Thanks for collecting these.|Good to have options.} {Which one can start soonest?|Do any of them include support?}"],
                  ["{The second one can start in %month%.|Only one includes support, the others charge extra.} {I'm leaning towards them.|That's my pick so far.}"],
                  ["{Sounds reasonable to me.|I'd agree.} {Let's run it past %team% first.|Can you check the contract terms with %team%?}"],
                  ["{Will do.|Sure, sending it to %team% today.}"]],
    },
    "hiring": {
        "subject": ["{Interview|Interviews} {on|next} %day%", "{Candidate|Candidates} for {the role|the opening}",
                    "{Can you join|Panel for} the interview on %day%?"],
        "steps": [["{We have %count% candidates lined up for %day%.|Interviews for the open role are on %day%.} "
                   "{Would you be able to join one of them?|Could you sit in on the afternoon one?}"],
                  ["{Happy to.|Sure, count me in.} {Afternoon works better for me.|Can you send me the CV beforehand?}"],
                  ["{Sending the details now.|I'll forward the CV.} {It's at %time%, about 45 minutes.|%person% will join as well.}"],
                  ["{Got it, thanks.|Thanks, see you there.} {I'll prepare a couple of questions.|I'll read it before.}"],
                  ["{Great, thank you!|Perfect.}"]],
    },
    "training": {
        "subject": ["{Training|Workshop} on %day%", "{Sign-up|Spots} for the %team% workshop", "{Session|Training} next %day%"],
        "steps": [["{There's a short training session on %day% at %time%|%team% is running a workshop on %day%}. "
                   "{Thought it might be useful for you.|A few people from our side are going.} {Want me to add your name?|Let me know if you're interested.}"],
                  ["{Yes, please add me.|Sounds useful, count me in.} {Is it in person or online?|Do I need to prepare anything?}"],
                  ["{Online, the link will come by email.|In the big meeting room, nothing to prepare.} {It's about an hour.|Should finish by lunch.}"],
                  ["{Perfect, thanks for thinking of me.|Great, thanks.}"]],
    },
    "access": {
        "subject": ["{Access|Login} to {the shared folder|the dashboard|the drive}", "{Can't open|Trouble opening} %doc%",
                    "{Permission|Access} request"],
        "steps": [["{I can't seem to open|I don't have access to} %doc% {in the shared folder|on the drive}. {Could you check the permissions?|Did it move?}"],
                  ["{Sorry about that, I've added you now.|My mistake, it was set to private.} {Try again?|Should work now.}"],
                  ["{Works now, thanks!|Got it, thank you.} {Also, is there a newer version?|Is this the latest version?}"],
                  ["{That's the latest one.|There's a newer one from %day%, I'll share that too.}"],
                  ["{Perfect, thanks.|Great.}"]],
    },
    "travel": {
        "subject": ["{Trip|Travel} {plans|details} for %month%", "{Booking|Bookings} for the %month% trip", "{Flights|Hotel} for next week"],
        "steps": [["{I'm starting to book the %month% trip.|Looking at travel for %month%.} {Are you still planning to come?|Do you want me to book your hotel too?}"],
                  ["{Yes, still planning on it.|I think so, waiting on one confirmation.} {Same hotel as last time would be great.|Anything near the office is fine.}"],
                  ["{Noted, I'll book that.|Okay, I'll hold a room.} {Arriving on %day%?|Coming back on %day2%?}"],
                  ["{Yes, %day% evening.|That's right.} {Thanks for organising.|Much appreciated.}"],
                  ["{No problem, will send the confirmation.|Done, booking reference to follow.}"]],
    },
    "feedback": {
        "subject": ["{Feedback|Your feedback} on %project%", "{How did|Thoughts on how} %project% {go|went}?", "{Quick|Short} feedback request"],
        "steps": [["{Now that %project% is wrapped up,|Looking back at %project%,} {I'd love your honest feedback.|what would you do differently next time?} "
                   "{Even a couple of lines helps.|No need for anything formal.}"],
                  ["{Overall it went well.|Mostly positive from my side.} {The planning could have started earlier,|Communication with %team% could be smoother,} "
                   "{but the result was good.|otherwise no complaints.}"],
                  ["{That's fair, thanks.|Really useful, thank you.} {I'll add it to the notes for next time.|I'll share it with %person%.}"]],
    },
    "office": {
        "subject": ["{Office|Building} {update|notice} for %day%", "{Desk|Room} booking for %day%", "{Meeting room|Room} for %day%?"],
        "steps": [["{Are you coming into the office on %day%?|Will you be in on %day%?} {I'm trying to book a room for a few of us.|The big room is free if we want it.}"],
                  ["{Yes, I'll be in.|I'm working from home that day, sorry.} {Morning or afternoon?|Can I dial in?}"],
                  ["{Morning, around %time%.|I'll set up a call link.} {Should be quick.|Nothing too long.}"],
                  ["{Sounds good.|Great, thanks.}"]],
    },
    "client_call": {
        "subject": ["{Prep|Notes} for the {client|customer} call", "{Before|Ahead of} %day%'s call", "{Client|Customer} call on %day%"],
        "steps": [["{Ahead of %day%'s call,|Before the client call on %day%,} {can we agree on who covers what?|it'd be good to align on the main points.} "
                   "{I can take the intro and %project%.|I'll cover the timeline if you take the rest.}"],
                  ["{Works for me.|Good plan.} {I'll take questions on pricing.|I'll handle the next steps part.} {Anything they've asked about already?|Should %person% join?}"],
                  ["{They asked about %project% last time.|%person% can join for the second half.} {I'll send a short agenda.|I'll update the notes.}"],
                  ["{Perfect.|Great, thanks.} {Talk before the call?|See you on %day%.}"],
                  ["{Yes, ten minutes before is enough.|Sounds good.}"]],
    },
    "reminder": {
        "subject": ["{Reminder|Friendly reminder}: %doc% due %day%", "{Don't forget|Reminder} - %day%", "{Gentle|Quick} reminder"],
        "steps": [["{Just a gentle reminder that|Quick reminder,} %doc% for %project% is due {on %day%|by end of %day%}. {Shout if you need more time.|Let me know if anything's blocking you.}"],
                  ["{Thanks for the reminder!|Thanks, on it.} {Should have it to you by %day%.|Might need until %day2%, if that's okay.}"],
                  ["{No problem.|That's fine.} {%day2% works.|Thanks for the update.}"],
                  ["{Thanks!|Appreciate it.}"]],
    },
    "handover": {
        "subject": ["{Handover|Cover} while I'm {away|out}", "{Out|Away} from %day%", "{Covering|Cover for} %project% next week"],
        "steps": [["{I'm out from %day% for a week.|I'll be on leave from %day%.} {Would you be able to keep an eye on %project% while I'm away?|Could you cover %project% while I'm out?} "
                   "{I'll leave notes.|It should be quiet.}"],
                  ["{Of course.|Sure, happy to.} {Anything urgent I should know about?|Who should I go to if something comes up?}"],
                  ["{Nothing urgent, just %doc%.|%person% knows the background.} {I'll send the notes on %day2%.|Everything is in the shared folder.}"],
                  ["{Great, enjoy the break!|Got it. Have a good time off!}"],
                  ["{Thanks, really appreciate it.|Thank you!}"]],
    },
    "welcome": {
        "subject": ["{Welcome aboard|Welcome to the team}!", "{Your first week|First week} plan", "{Welcome|Hello} and {a few links|first steps}"],
        "steps": [["{Welcome to the team!|Great to have you on board.} {I'll be your contact for %project% for now.|I'm looking after your first week.} "
                   "{Let me know if anything is unclear.|Shout if you need anything at all.}"],
                  ["{Thank you, happy to be here!|Thanks so much.} {Is there anything I should read first?|When should we meet?}"],
                  ["{Start with %doc%, it gives a good overview.|Let's meet on %day% at %time%.} {%person% will also say hello.|No rush on anything else.}"],
                  ["{Great, I'll read it today.|Sounds good, see you then.}"]],
    },
    "survey": {
        "subject": ["{Short|Quick} survey from %team%", "{Two-minute|Quick} survey", "{Your input|Input needed} on %project%"],
        "steps": [["{%team% is running a short survey about %project%.|We're collecting input on %project%.} {It takes two minutes.|Only %count% questions.} "
                   "{Would you mind filling it in by %day%?|Your view would help.}"],
                  ["{Sure, done!|Happy to.} {One question was a bit unclear though.|Is it anonymous?}"],
                  ["{Thanks!|Thanks for filling it in.} {Yes, it's anonymous.|Good to know, I'll pass that on.}"]],
    },
    "booking": {
        "subject": ["{Venue|Room} for {the %month% event|%project%}", "{Event|Venue} options", "{Booking|Holding} a date in %month%"],
        "steps": [["{I'm looking at venues for %project%.|We need to book a place for the %month% event.} {I have %count% options.|There are a few good options.} "
                   "{Any preference on location?|Do you have a date in mind?}"],
                  ["{Somewhere central would be best.|Anywhere close to the station.} {Mid-%month% works for most people.|Avoid the last week of %month%.}"],
                  ["{Noted, I'll hold a date.|Okay, I'll shortlist the central ones.} {Will send options by %day%.|I'll check prices.}"],
                  ["{Great, thanks.|Perfect.}"]],
    },
    "it_issue": {
        "subject": ["{Laptop|VPN|Printer} {issue|problem}", "{Is the VPN|Is email} slow for you too?", "{Quick IT|Tech} question"],
        "steps": [["{Is the VPN slow for you as well today?|Is anyone else having trouble with the shared drive?} {It keeps dropping for me.|Files take ages to open.}"],
                  ["{Yes, same here this morning.|It was slow earlier, seems fine now.} {IT said they're looking at it.|Try reconnecting.}"],
                  ["{Reconnecting helped, thanks.|Thanks, I'll wait for IT then.}"],
                  ["{No problem.|Good to hear.}"]],
    },
    "kudos": {
        "subject": ["{Great job|Well done} on %project%", "{Thanks|Thank you} for %day%", "{Nice work|Great work} on %doc%"],
        "steps": [["{Just wanted to say great job on %project%.|Really nice work on %doc%.} {%team% was impressed.|It made a big difference.}"],
                  ["{Thank you, that means a lot!|Thanks, appreciate you saying that.} {It was a real team effort.|%person% did a lot of the heavy lifting.}"],
                  ["{Well deserved.|Please pass on my thanks to %person% too.}"]],
    },
    "contract": {
        "subject": ["{Contract|Agreement} {renewal|review}", "{Renewal|Contract} for %project%", "{Signed|Final} {contract|agreement}?"],
        "steps": [["{The contract for %project% is up for renewal in %month%.|Legal sent back the agreement for %project%.} "
                   "{Can you have a look at the changes?|Only a few small edits.}"],
                  ["{Sure, send it over.|Will do.} {Are the payment terms the same?|Did they change the notice period?}"],
                  ["{Same terms, just a new start date.|They shortened the notice period slightly.} {Otherwise identical.|Nothing major.}"],
                  ["{Looks fine to me then.|Okay, I'm happy to sign.} {I'll send it back by %day%.|Let's go ahead.}"],
                  ["{Great, thanks.|Perfect, I'll let legal know.}"]],
    },
    "newsletter": {
        "subject": ["{Item|Something} for the {newsletter|team update}", "{Newsletter|Update} for %month%", "{Story|Piece} for the %month% newsletter"],
        "steps": [["{I'm putting together the %month% newsletter.|The team update goes out on %day%.} {Anything from your side worth including?|Would %project% be a good story?}"],
                  ["{Yes, %project% would be good.|Maybe a short note on %project%.} {I can write a few lines.|%person% could write it up.}"],
                  ["{That would be great.|Perfect.} {Could I have it by %day2%?|A paragraph is plenty.}"],
                  ["{Sure, will send it by then.|No problem.}"]],
    },
    "lunch_team": {
        "subject": ["{Team|Group} lunch on %day%", "{Lunch|Drinks} {for|with} the team?", "{Celebrating|Team lunch for} %project%"],
        "steps": [["{We're thinking of a team lunch on %day% to celebrate %project%.|A few of us are going to %place% on %day%.} {Can you make it?|Want to join?}"],
                  ["{I'd love to!|Count me in.} {What time?|Is it at %place%?}"],
                  ["{Around %time%.|Yes, at %place%.} {I'll book for the group.|Just turn up.}"],
                  ["{See you there!|Great, thanks for organising.}"]],
    },
    "deadline": {
        "subject": ["{Deadline|Timeline} for %project%", "{Moving|Pushing} the deadline?", "{Can we extend|More time for} %doc%?"],
        "steps": [["{Would it be possible to push the deadline for %doc% to %day2%?|I might need a couple of extra days for %doc%.} "
                   "{Still waiting on input from %team%.|%person% is out this week.}"],
                  ["{That should be fine.|No problem.} {%day2% still works for us.|Just keep me posted.}"],
                  ["{Thank you, appreciate it.|Great, thanks for understanding.}"]],
    },
    "data_request": {
        "subject": ["{Data|Numbers} request for %project%", "{Could you send|Request:} the {list|export} for %project%", "{List|Export} needed by %day%"],
        "steps": [["{Could you send me the latest list for %project%?|I need an export of the %month% data for %project%.} {By %day% if possible.|No rush.}"],
                  ["{Sure.|Of course.} {Excel or CSV?|Do you need all columns or just the main ones?}"],
                  ["{Excel is easiest.|Just the main columns is fine.} {Thanks!|Thank you.}"],
                  ["{Sent, let me know if anything is missing.|Done, it's in the shared folder.}"],
                  ["{Got it, thanks!|Perfect, thank you.}"]],
    },
    "process": {
        "subject": ["{New process|Process change} for %project%", "{Change|Small change} to how we handle %project%",
                    "{Heads-up|FYI}: new {form|approval step}"],
        "steps": [["{Heads-up: from %month%, %team% wants a short approval step for %project%.|We're changing how we handle %project% from next month.} "
                   "{It's a small change.|Shouldn't add much work.}"],
                  ["{Thanks for flagging.|Good to know.} {Is there a form?|Who approves it?}"],
                  ["{%person% approves it, there's a short form.|Yes, it's a one-page form.} {I'll send the link.|I'll share it on %day%.}"],
                  ["{Great, thanks.|Perfect.}"]],
    },
    "brainstorm": {
        "subject": ["{Ideas|Brainstorm} for %project%", "{Thirty minutes|Half an hour} to brainstorm?", "{Ideas|Thoughts} for the %month% plan"],
        "steps": [["{I'd like to get a few ideas together for %project%.|We need a fresh angle on %project%.} {Would you join a short brainstorm on %day%?|Any initial thoughts?}"],
                  ["{Happy to join.|Definitely.} {I have %count% ideas already.|One thought: we could involve %team% earlier.}"],
                  ["{Love that.|Good idea.} {Bring them on %day%.|Let's discuss on %day%.}"],
                  ["{Will do.|See you then.}"]],
    },
    "approval": {
        "subject": ["{Approval|Sign-off} needed for %doc%", "{Can you approve|Sign-off on} %doc%?", "{Waiting on|Need} your sign-off"],
        "steps": [["{Could you approve %doc% when you get a moment?|%doc% is ready for your sign-off.} {%team% has already reviewed it.|No changes since %day%.}"],
                  ["{Approved.|Done, approved.} {One small typo on page two, but fine otherwise.|Thanks for getting this together.}"],
                  ["{Thanks, I'll fix the typo.|Great, thank you.}"]],
    },
    "catchup": {
        "subject": ["{Catch-up|1:1} {this week|on %day%}", "{Our|Monthly} catch-up", "{Time for|Quick} catch-up?"],
        "steps": [["{It's been a while since our last catch-up.|Shall we do our monthly catch-up?} {Does %day% work?|Any time on %day% or %day2%?}"],
                  ["{%day2% is better for me.|%day% works.} {%time%?|Around %time%?|Any time after %time%.}"],
                  ["{%time% it is.|Done, I've put it in.} {Anything you want to cover?|I'll bring the %project% update.}"],
                  ["{Just %project% and the %month% plan.|Nothing special, just a general update.}"],
                  ["{Sounds good, see you then.|Great.}"]],
    },
})


CLOSERS_SHORT = ["{Thanks!|Thanks,|Cheers,|Best,}", "", "{Thanks|Speak soon}."]
# A person signs off the same way most of the time: each sender has a habit (picked from
# their name), with the odd exception.
SIGNOFF_HABITS = ["Thanks,\n{first}", "Best,\n{first}", "{first}", "Cheers,\n{first}", "Best regards,\n{full}",
                  "Thanks!\n{first}", "Regards,\n{full}", "- {first}", "Many thanks,\n{first}", "Kind regards,\n{full}"]
SMALL_TALK = ["Hope your week is going well.", "Hope you had a good weekend.", "Hope you're keeping well.",
              "Hope the week's been kind so far.", "Hope things are calmer on your side.", "Good to hear from you."]
PS_LINES = ["P.S. {Did you get a chance to look at %doc%?|Thanks again for %day%.|Let me know if %day2% still works.}",
            "P.S. {%person% says hi.|I'll be out on %day2% afternoon.}"]
MOBILE_SIGS = ["Sent from my iPhone", "Sent from my phone", "Sent from Outlook for Android", "Sent from my iPad"]


def _habit(name: str) -> int:
    return sum(ord(ch) for ch in (name or "x")) % len(SIGNOFF_HABITS)


def _compose(body: str, sender_name: str, recipient_name: str, tag: str, rng, greet: bool = True,
             seed: str = "", short: bool = False) -> str:
    """greeting + body + sign-off in this sender's habit. No tag line any more (2026-11-26):
    the receiving side finds warmup mail by its Message-ID instead."""
    greeting = ""
    if greet and rng.random() > 0.12:
        greeting = rng.choice(GREETINGS).replace("{first}", _first(recipient_name)) + "\n\n"
    text = fill(spin(body, rng), seed)
    if greet and not short and rng.random() < 0.15:
        text = rng.choice(SMALL_TALK) + " " + text
    habit = SIGNOFF_HABITS[_habit(sender_name)] if rng.random() < 0.8 else rng.choice(SIGNOFF_HABITS)
    full = (sender_name or "").strip() or _first(sender_name)
    sign = habit.replace("{first}", _first(sender_name)).replace("{full}", full)
    out = greeting + text + "\n\n" + sign
    if not short and rng.random() < 0.06:
        out += "\n\n" + fill(spin(rng.choice(PS_LINES), rng), seed)
    if short and rng.random() < 0.07:
        out += "\n\n" + rng.choice(MOBILE_SIGS)
    if tag:
        out += "\n\n" + tag
    return out


def new_scenario(sender_name: str, recipient_name: str, tag: str = "", rng: random.Random = random, seed: str = "") -> dict:
    """{topic, subject, body} of the first email of a conversation. `seed` (the thread id's
    random part) fixes the conversation's details -- project, document, day -- for every reply."""
    topic = rng.choice(list(SCENARIOS))
    sc = SCENARIOS[topic]
    subject = fill(spin(rng.choice(sc["subject"]), rng), seed)
    if rng.random() < 0.08:   # people don't always capitalise
        subject = subject[:1].lower() + subject[1:]
    return {"topic": topic, "subject": subject,
            "body": _compose(rng.choice(sc["steps"][0]), sender_name, recipient_name, tag, rng, seed=seed)}


def scenario_reply(topic: str, depth: int, sender_name: str, recipient_name: str, tag: str = "",
                   rng: random.Random = random, seed: str = "") -> str:
    """The message at `depth` (1..) of a conversation about `topic`."""
    steps = SCENARIOS[topic]["steps"]
    # past the scripted steps the conversation goes on with short follow-ups, not the last step again
    body = rng.choice(steps[depth]) if depth < len(steps) else spin(rng.choice(FOLLOWUPS), rng)
    return _compose(body, sender_name, recipient_name, tag, rng, greet=depth <= 1 or rng.random() < 0.3,
                    seed=seed, short=True)   # replies: no small talk or P.S., the odd "Sent from my phone"
