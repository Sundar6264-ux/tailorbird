"""Free, local, rule-based Q&A about how Tailorbird works, plus a handful of
entries about Job Portal (see the "Job Portal" category) since this widget
also renders on the Flockara umbrella homepage, which represents both apps -
no API calls, no ongoing cost, ever. Deliberately NOT an LLM: every answer is a
real, pre-written piece of text about actual app behavior, matched to a
question via word-overlap similarity (same underlying technique as
app/jd_similarity.py's near-duplicate JD detection, re-tuned here for much
shorter text - a typical question is 5-15 words, not a multi-paragraph JD,
so the length guard and threshold that make sense there don't transfer
as-is).

Because there's no model generating text, this can never hallucinate a
plausible-sounding wrong answer - the worst case is an honest "not sure",
never confident-sounding fiction. That's the whole point of keeping this
rule-based rather than reaching for the fast model: zero cost AND zero risk of
answering a billing/data question incorrectly.

Keeping the knowledge base a comprehensive, code-maintained list (like
job_naming.py's abbreviation dict) rather than something editable through
an admin UI - it changes only when the app's real behavior changes, same
cadence as this file itself.
"""

from __future__ import annotations

import re

_WORD_RE = re.compile(r"[a-z0-9]+")

# Real testing against plausible questions showed the obvious naive version
# (score on every word) kept matching on the wrong entry - "why is my job
# marked as duplicate" was pulled toward an unrelated entry because they
# both happen to share "why"/"is"/"my"/"job". Filtering these out before
# scoring is what actually fixed it - on a 5-15 word question, common
# words dominate the overlap count and drown out the two or three words
# that actually carry the topic.
_STOPWORDS = {
    "a", "am", "an", "and", "are", "as", "at", "be", "been", "but", "by",
    "can", "could", "did", "do", "does", "doing", "don", "for", "from",
    "get", "got", "had", "has", "have", "how", "i", "if", "in", "into",
    "is", "it", "its", "me", "my", "of", "on", "or", "our", "should",
    "that", "the", "their", "there", "they", "this", "to", "up", "was",
    "we", "were", "what", "when", "where", "which", "who", "why", "will",
    "with", "would", "you", "your",
}

# Below these, a match isn't worth trusting - short questions have few words
# to overlap on, so thresholds here are deliberately lower than
# jd_similarity.py's 0.90 (that's tuned for two long documents that should
# be near-verbatim; this is tuned for "did they ask about roughly the same
# topic").
CONFIDENT_THRESHOLD = 0.40
WEAK_THRESHOLD = 0.20


def _tokens(text: str) -> set[str]:
    words = _WORD_RE.findall(text.lower())
    return {w for w in words if w not in _STOPWORDS}


def _similarity(a: set[str], b: set[str]) -> float:
    if not a or not b:
        return 0.0
    return len(a & b) / len(a | b)


# Each entry: a category (matches the Help tab's own sections, so answers
# and the in-app guide never contradict each other), several real phrasings
# of the same question (more phrasings = more robust matching), and the
# actual answer.
KNOWLEDGE_BASE = [
    {
        "category": "Getting started",
        "phrases": [
            "how does it work",
            "how does this app work",
            "how does tailorbird work",
            "what does tailorbird do",
            "what is tailorbird",
            "what is this app",
            "explain this app",
            "how do I use this app",
        ],
        "answer": "Pick a resume, then paste or upload one or more job descriptions. "
                  "The model scores each job against your resume, tailors a fit-scored "
                  "PDF for the ones worth pursuing, and emails you the results with a "
                  "live application tracker on your account dashboard. You sign in "
                  "and bring your own LLM API key to bill your own usage.",
    },
    {
        "category": "Getting started",
        "phrases": [
            "how do I get started",
            "how do I sign up",
            "do I need to create an account",
            "do I need to sign up",
        ],
        "answer": "Create one Flockara account at flockara.com/signup and confirm your "
                  "email. It covers Tailorbird and Job Portal together; an administrator "
                  "approves each product and emails you when it is ready. Then sign in, "
                  "add your resume, and add your own API key on the API Key tab before "
                  "tailoring anything.",
    },
    {
        "category": "Getting started",
        "phrases": [
            "how much does tailorbird cost",
            "is tailorbird free",
            "is there a subscription fee",
            "do I have to pay to use this app",
            "how does billing work",
            "how does the billing work here",
        ],
        "answer": "Tailorbird itself charges no subscription or usage fee, you bring "
                  "your own LLM API key and pay the LLM provider directly for what you "
                  "actually use (tailoring, cover letters, interview prep). Every real "
                  "cost is shown up front as an estimate and tracked afterward on your "
                  "Billing tab.",
    },
    {
        "category": "Resumes",
        "phrases": [
            "which resume gets tailored",
            "how do I pick which resume is used",
            "does it automatically choose my resume",
            "how do I choose my resume",
        ],
        "answer": "Never automatic, the intake page's \"Whose resume\" dropdown is "
                  "always a deliberate choice at submit time. It defaults to whichever "
                  "resume you updated most recently, but you can change it before "
                  "every submission.",
    },
    {
        "category": "Resumes",
        "phrases": [
            "can I have more than one resume",
            "how many resumes can I save",
            "multiple resumes",
        ],
        "answer": "Yes, save as many named resumes as you want from the Resumes tab. "
                  "If you have at least two with real application outcomes, the "
                  "Overview tab also shows which one actually performs better in "
                  "real interviews/offers.",
    },
    {
        "category": "Resumes",
        "phrases": [
            "can I edit my resume for free",
            "does editing my resume cost money",
            "is editing json free",
        ],
        "answer": "Yes, editing the JSON directly on the Resumes tab is completely "
                  "free, only uploading a new file for auto-fill (which reads and "
                  "parses it with the model) costs anything.",
    },
    {
        "category": "Uploads",
        "phrases": [
            "how should I name my uploaded files",
            "filename convention",
            "how does it know the company and role",
            "why is my company name wrong",
            "why didn't it recognize my company",
        ],
        "answer": "Name files Company_Role.txt (e.g. Google_Software_Engineer.txt or "
                  "google_swe.txt) for the cleanest result, it's a free, local text "
                  "split, no API call involved. It won't fix a company's own stylized "
                  "casing (like IBM or JPMorgan) or expand an abbreviation outside a "
                  "small built-in list, but it'll still tailor correctly either way, "
                  "just with a less polished label in your tracker.",
    },
    {
        "category": "Uploads",
        "phrases": [
            "can I paste a job description instead of uploading",
            "single job vs batch",
            "how many jobs can I submit at once",
        ],
        "answer": "Both work the same way under the hood, paste one job at a time on "
                  "the Resume & Jobs tab, or upload any number of .txt files at once "
                  "for a real batch. Either way it lands in your Applications tracker "
                  "identically.",
    },
    {
        "category": "Tracker",
        "phrases": [
            "what does duplicate mean in my tracker",
            "why does a job say duplicate",
            "was I charged for a duplicate job",
        ],
        "answer": "A Duplicate badge means the job description was recognized as the "
                  "same as one already tailored (or already in the same batch) and was "
                  "skipped on purpose, it never cost anything. This includes near-"
                  "duplicates too, like the same posting reposted on a different job "
                  "board with different formatting around it.",
    },
    {
        "category": "Tracker",
        "phrases": [
            "why did my job fail to tailor",
            "what does failed mean in the tracker",
            "why wasn't my resume tailored for this job",
            "job fit floor",
        ],
        "answer": "A job scoring below your fit floor gets rejected before the "
                  "expensive tailoring step, to avoid spending money tailoring a "
                  "resume for a role you're clearly not a match for. Click \"Why?\" "
                  "next to a Failed badge to see the exact reason, it still cost a "
                  "small amount for the initial scoring check, just not the full "
                  "tailoring cost.",
    },
    {
        "category": "Tracker",
        "phrases": [
            "what happens if a job fails",
            "what happens when tailoring fails",
            "does a failed job disappear",
            "what does it do with jobs that fail",
        ],
        "answer": "A job that fails still gets a row in your tracker with a Failed "
                  "badge instead of silently vanishing, click \"Why?\" to see the "
                  "actual reason (most commonly, the job scored below your fit "
                  "floor).",
    },
    {
        "category": "Tracker",
        "phrases": [
            "how do I update my application status",
            "what are the status options",
            "applied interview offer rejected withdrawn",
        ],
        "answer": "Use the Status dropdown on any row in your Applications tab: Not "
                  "yet applied, Applied, Interview, Offer, Rejected, or Withdrawn. "
                  "This is entirely manual, the app has no way to know you actually "
                  "applied or heard back unless you tell it.",
    },
    {
        "category": "Tracker",
        "phrases": [
            "how do I search my applications",
            "can I filter my applications",
            "can I export my applications",
            "download my tracker as csv",
        ],
        "answer": "Yes to all three, the toolbar above the Applications table "
                  "searches company, role, and job description text as you type, has "
                  "dropdown filters for status and result, and an Export CSV button "
                  "that downloads exactly what's currently visible given your active "
                  "search/filter.",
    },
    {
        "category": "Tracker",
        "phrases": [
            "what does needs attention mean",
            "why is there a warning on my overview tab",
            "forgot to apply notice",
            "how do i clear the needs attention notice",
        ],
        "answer": "That amber notice flags two things: applications sitting at "
                  "Applied/Interview with no status update in over a week (a nudge to "
                  "follow up), or resumes tailored days ago but still marked \"Not yet "
                  "applied\" (a nudge you may have forgotten to actually send it, or "
                  "forgotten to mark it). If you genuinely decided not to send one, "
                  "delete it from the tracker (the small trash icon next to each row's "
                  "status), that clears it from this notice for good, instead of it "
                  "nagging you every time you open the dashboard. Deleted jobs sit in "
                  "\"Recently deleted\" for 7 days in case you want them back.",
    },
    {
        "category": "Success rates",
        "phrases": [
            "what is tailoring success rate",
            "what is resume success rate",
            "what is job success rate",
            "difference between tailoring success rate and job success rate",
            "why are there two success rate stats",
        ],
        "answer": "They measure genuinely different things. Tailoring success rate "
                  "(renamed from Resume success rate, since the old name read like a "
                  "real-world conversion rate) is about whether the model could produce a "
                  "tailored resume at all, a job below your fit floor counts against "
                  "it even though nothing broke. Job success rate is about real-world "
                  "outcomes: an Interview or Offer, divided by every job you've "
                  "actually applied to (jobs still marked \"Not yet applied\" don't "
                  "count either way).",
    },
    {
        "category": "Billing",
        "phrases": [
            "why do I need my own api key",
            "do I need an LLM api key",
            "where do I get an api key",
            "can I use the shared key",
        ],
        "answer": "Your account bills to your own LLM API key, set from the API "
                  "Key tab (encrypted at rest under a passphrase only you know), get "
                  "one at console.anthropic.com if you don't have one. Non-admin "
                  "accounts have no fallback to any shared key.",
    },
    {
        "category": "Billing",
        "phrases": [
            "what does actual vs estimated mean",
            "why does my cost say estimated",
            "when does an estimate become actual",
        ],
        "answer": "Estimated means a pre-run cost projection that hasn't been confirmed "
                  "yet; actual means the real, measured cost. Batch-mode runs upgrade "
                  "from estimated to actual once the batch finishes and real usage is "
                  "fetched back from the LLM provider; instant-mode runs stay estimated, "
                  "honestly labeled, since there's no batch to pull real numbers from.",
    },
    {
        "category": "Billing",
        "phrases": [
            "does a rejected job still cost money",
            "am I charged for jobs below the fit floor",
            "what's the average cost per job based on",
        ],
        "answer": "Yes, avg. cost per job divides total spend by every job "
                  "SUBMITTED, not just the ones that got tailored, on purpose: a job "
                  "rejected below the fit floor still cost a real keyword-scoring "
                  "call even though nothing got tailored.",
    },
    {
        "category": "Billing",
        "phrases": [
            "how much does a cover letter cost",
            "how much does interview prep cost",
            "is cover letter generation free",
            "who pays for cover letters",
        ],
        "answer": "Both are optional, on-demand, and billed to your own API key only, "
                  "never any shared/admin key, even on an admin account. The estimated "
                  "cost is shown right next to the Generate button before you click, "
                  "and the real charge lands in your Billing tab afterward.",
    },
    {
        "category": "Cover letters & interview prep",
        "phrases": [
            "how do I generate a cover letter",
            "when does the cover letter button show up",
        ],
        "answer": "A Generate button appears in the tracker's Cover letter column once "
                  "a job has been successfully tailored. It works only from the resume "
                  "actually used for that job, and writes honestly rather than "
                  "inventing experience if the match is genuinely weak.",
    },
    {
        "category": "Cover letters & interview prep",
        "phrases": [
            "how do I get interview prep questions",
            "when does interview prep show up",
            "quick vs thorough interview prep",
        ],
        "answer": "Interview prep shows up once you mark a job's status as Interview. "
                  "Pick Quick (cheaper, a reasonable first pass) or Thorough (more "
                  "expensive, more insight into gaps between your resume and the "
                  "job), both estimated costs are shown side by side before you "
                  "generate.",
    },
    {
        "category": "Batch settings",
        "phrases": [
            "batch vs instant mode",
            "what's the difference between batch and instant",
            "why is instant more expensive",
        ],
        "answer": "Batch mode queues jobs through the LLM provider's Batches API at roughly "
                  "half price, with unpredictable queue timing. Instant mode runs "
                  "immediately at full price, with no queue wait. Batch is the "
                  "recommended default unless you genuinely can't wait.",
    },
    {
        "category": "Batch settings",
        "phrases": [
            "what does thinking effort do",
            "how do I reduce cost",
            "what effort level should I use",
            "low medium high effort",
        ],
        "answer": "Effort controls how much reasoning the model spends per resume, and "
                  "it's the single biggest cost lever, thinking tokens can be over "
                  "80% of a run's total cost at high effort. Medium effort cuts real "
                  "cost substantially with a smaller quality tradeoff than it sounds "
                  "like; it's a manual per-run choice on the Run Settings tab, not "
                  "something the app silently changes for you.",
    },
    {
        "category": "Batch settings",
        "phrases": [
            "what does the fit floor setting do",
            "how do I change the fit floor",
            "what's a good fit floor value",
        ],
        "answer": "The fit floor is a cost gate, not a quality dial, it decides "
                  "whether a job is worth the expensive tailoring call at all, based "
                  "on a cheap pre-check against your full resume. It doesn't change "
                  "how well any resume that does get tailored matches. It's a slider "
                  "on the Run Settings tab, adjustable per run.",
    },
    {
        "category": "Account & login",
        "phrases": [
            "how do I reset my password",
            "I forgot my password",
        ],
        "answer": "For a Flockara account, use \"Forgot password\" at flockara.com/signin "
                  "(or go to flockara.com/forgot). For an older Tailorbird login, use "
                  "\"Forgot password\" on the Tailorbird sign-in screen. Either way you get "
                  "an emailed reset link, valid for 1 hour, if the account exists.",
    },
    {
        "category": "Account & login",
        "phrases": [
            "how do I change my email address",
            "how do I change my username",
            "how do I change my name on my account",
            "can I update my account details",
        ],
        "answer": "Yes, your name, username, and email are all editable on the "
                  "Profile tab of your account dashboard.",
    },
    {
        "category": "Account & login",
        "phrases": [
            "why did I get signed out",
            "how long does my session last",
            "session timeout",
        ],
        "answer": "Sessions use a 5-hour sliding inactivity timeout, as long as "
                  "you're doing something, it keeps extending; if you step away for "
                  "5+ hours, you'll need to sign in again.",
    },
    {
        "category": "This chatbot",
        "phrases": [
            "does this chatbot use ai",
            "is this bot powered by an llm",
            "does asking you a question cost money",
            "is this chatbot free",
            "are you an ai",
            "do I get charged for chatting with you",
            "does it cost money to talk to you",
            "will I be charged for using this chat",
        ],
        "answer": "No, this chatbot never calls the model or any paid API. It matches "
                  "your question against a fixed set of real answers about how "
                  "Tailorbird works, entirely on this server, at zero cost. That "
                  "also means it can only answer questions about the app itself, "
                  "not write anything for you or answer general questions.",
    },
    {
        "category": "This chatbot",
        "phrases": [
            "what can this bot help with",
            "what can I ask you",
            "what kind of questions do you answer",
        ],
        "answer": "Ask me how Tailorbird, Job Portal or the Flockara workspace works: "
                  "resumes, uploads, sending jobs to Tailorbird, the application tracker, "
                  "work authorization filters, billing, cover letters and interview prep, "
                  "batch settings, or your account. I can't write resumes or cover "
                  "letters, or answer anything outside these apps.",
    },
    {
        "category": "Delivery",
        "phrases": [
            "how do I get my results",
            "does it email me the pdf",
            "google drive delivery",
            "why didn't I get a drive link",
        ],
        "answer": "Every result is delivered by email, always, Google Drive delivery "
                  "is an optional extra on top (a shareable folder link, since Gmail "
                  "caps attachments at 25MB) and quietly falls back to a plain zip "
                  "attachment if Drive isn't available, so you still get your results "
                  "either way.",
    },
    {
        "category": "Getting started",
        "phrases": [
            "what is flockara",
            "what apps do you have",
            "what other apps are there",
            "what's job portal",
            "tell me about job portal",
            "is job portal the same as tailorbird",
        ],
        "answer": "Flockara is the umbrella for Soma's apps: Tailorbird (AI resume "
                  "tailoring) and Job Portal (jobs.flockara.com, which sweeps company job "
                  "boards daily and ranks openings against your resume with no AI call). "
                  "One Flockara account signs you in to both, and the Flockara workspace "
                  "at flockara.com/workspace ties them together: find a job in Job Portal, "
                  "send it to Tailorbird, and track the application in one place.",
    },
    {
        "category": "Job Portal",
        "phrases": [
            "how does job portal work",
            "what does job portal do",
            "how does the job portal score jobs",
        ],
        "answer": "Job Portal sweeps company job boards across several applicant-"
                  "tracking systems every day and keeps only recent postings. Paste or "
                  "upload your resume once and every result gets a fit score computed "
                  "locally on the server (plain text similarity, not an AI call), no "
                  "API key needed, and your resume text never leaves the server.",
    },
    {
        "category": "Job Portal",
        "phrases": [
            "how do I get a job portal account",
            "how do I sign up for job portal",
            "does job portal need approval",
        ],
        "answer": "Create one Flockara account at flockara.com/signup and ask for Job "
                  "Portal (you can pick both apps). An administrator approves it and you "
                  "get an email. Then press \"Continue with Flockara\" on the Job Portal "
                  "sign-in page. Older Job Portal logins keep working.",
    },
    {
        "category": "Job Portal",
        "phrases": [
            "can I refresh job portal myself",
            "why is there no refresh button",
            "how often does job portal update",
        ],
        "answer": "Job Portal re-sweeps every board automatically once a day, a "
                  "manual \"Refresh live data\" button also exists, but it's admin-only "
                  "(it's a heavier, system-wide operation, not a per-user action), so a "
                  "regular account won't see it.",
    },
    {
        "category": "Job Portal",
        "phrases": [
            "how do I export job descriptions",
            "can I download jobs from job portal",
            "how long do postings stay",
        ],
        "answer": "Select any roles you want and export them as a ZIP of full job "
                  "descriptions, each with its apply link. Postings themselves vanish "
                  "from the store a set number of days after they leave their board, "
                  "so the list stays current rather than growing forever.",
    },

    {
        "category": "Flockara workspace",
        "phrases": [
            "what is the flockara workspace",
            "what is the workspace",
            "how do job portal and tailorbird work together",
            "what does the workspace do",
        ],
        "answer": "The workspace (flockara.com/workspace) is where your two apps meet. "
                  "Find a role in Job Portal, press \"Tailor and add to queue\", confirm "
                  "the base resume, and Tailorbird tailors a resume for it. Every job you "
                  "send becomes an application you can review, answer screening questions "
                  "for, and track until you apply.",
    },
    {
        "category": "Flockara workspace",
        "phrases": [
            "how do I send a job to tailorbird",
            "how do I tailor a job from job portal",
            "can I send several jobs at once",
            "tailor and add to queue",
        ],
        "answer": "In Job Portal, press \"Tailor and add to queue\" on a job, or tick "
                  "several and press \"Tailor selected in Tailorbird\" (up to 25 at once). "
                  "You confirm the base resume on Flockara, then they are tailored with your "
                  "own API key. If your key is not unlocked yet, they wait as drafts until "
                  "you unlock it on the Tailorbird API Key tab.",
    },
    {
        "category": "Flockara workspace",
        "phrases": [
            "how do I avoid applying to the same job twice",
            "will it stop duplicate applications",
            "how do I know which jobs I already sent",
            "what do the badges in job portal mean",
        ],
        "answer": "Every job you send is marked in Job Portal with a Tailorbird badge "
                  "(In queue, Tailoring, Tailored, Applied, or Tailoring failed) that "
                  "updates by itself, and it is marked downloaded. If you send the same job "
                  "again, Flockara shows the application you already have and asks before "
                  "making another version.",
    },
    {
        "category": "Flockara workspace",
        "phrases": [
            "does it apply for me",
            "does flockara submit my application",
            "can it apply to jobs automatically",
        ],
        "answer": "No. Nothing is ever submitted without you reviewing and confirming "
                  "that exact application. You review the tailored resume and your "
                  "answers, then apply on the employer's site. Direct submission to "
                  "employer systems is not switched on yet.",
    },
    {
        "category": "Flockara workspace",
        "phrases": [
            "what is screening q&a",
            "what are screening answers",
            "where do I save answers to application questions",
        ],
        "answer": "Screening Q&A in the workspace keeps your answers to common "
                  "application questions (work authorization, notice period, and so on), "
                  "encrypted, so each application can reuse them. Answers marked sensitive "
                  "or role specific are always shown for review before they are used.",
    },
    {
        "category": "Flockara workspace",
        "phrases": [
            "how do I switch between apps",
            "how do I go from job portal to tailorbird",
            "how do I get back to the workspace",
        ],
        "answer": "Use the links at the top: Job Portal's menu has Tailorbird and "
                  "Workspace, Tailorbird's dashboard has Flockara workspace and Job Portal, "
                  "and the workspace header has both apps. With a Flockara account you "
                  "arrive signed in.",
    },
    {
        "category": "Job Portal",
        "phrases": [
            "how do I find jobs that sponsor visas",
            "how do I filter for opt or stem opt jobs",
            "can I hide jobs that need us citizenship",
            "how do I hide security clearance jobs",
            "f1 opt friendly jobs",
        ],
        "answer": "In Job Portal's Search panel, under \"US work authorization\", press "
                  "\"Set for F-1 OPT / STEM OPT in the US\". It keeps US roles and hides "
                  "ones whose description requires US citizenship or a green card, a "
                  "security clearance, or says there is no sponsorship. You can also show "
                  "only roles that sponsor or welcome OPT, or only E-Verify employers. The "
                  "tags are read from the description, so confirm on the employer's page.",
    },
    {
        "category": "Job Portal",
        "phrases": [
            "how do keywords work in job portal",
            "how do I search for a phrase",
            "can I search for either of two words",
            "why does java show javascript jobs",
        ],
        "answer": "Every word must appear as a whole word, with common endings allowed "
                  "(engineer also finds engineering, but java never matches JavaScript). "
                  "Put a phrase in quotes, like \"machine learning\", and use OR between "
                  "words for either one, like react OR vue.",
    },
]


def _slugify(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")


# A stable id per entry, for the "browse topics" drill-down (help_entry
# needs to fetch one exact entry by id, deterministically - never re-running
# the fuzzy scorer, so a topic you deliberately clicked always shows exactly
# that answer). Derived from the category plus the entry's own first phrase
# rather than hand-typed, since hand-typing ~30 ids invites drift as entries
# get added/reworded; the assertion below fails loudly (at import time, so
# on app startup) if that derivation ever collides.
for _entry in KNOWLEDGE_BASE:
    _entry["id"] = _slugify(_entry["category"] + " " + _entry["phrases"][0])
_seen_ids: set[str] = set()
for _entry in KNOWLEDGE_BASE:
    assert _entry["id"] not in _seen_ids, f"faq_bot: duplicate entry id {_entry['id']!r}"
    _seen_ids.add(_entry["id"])

# Categories worth showing to a visitor who hasn't signed in yet, when
# "browse topics" is opened before login - trimmed to what's relevant before
# you have an account or any real usage: what the app does, whether it
# costs anything, and how to sign in/reset a password. The rest (tracker,
# billing ledger detail, cover letters, batch settings, upload naming, ...)
# only makes sense once you've actually started using the app.
PRE_LOGIN_CATEGORIES = [
    "Getting started", "Flockara workspace", "Job Portal", "Billing", "Account & login", "This chatbot",
]


def answer(question: str) -> dict:
    """Best-effort answer to a free-text question about the app.

    Returns {"answer": str | None, "confident": bool, "category": str | None}.
    `answer` is None only when nothing matched even weakly - callers should
    show a plain "not sure, try the Help tab" message rather than treat that
    as an error.
    """
    q_tokens = _tokens(question)
    best_entry = None
    best_score = 0.0
    for entry in KNOWLEDGE_BASE:
        for phrase in entry["phrases"]:
            score = _similarity(q_tokens, _tokens(phrase))
            if score > best_score:
                best_score = score
                best_entry = entry

    if best_entry and best_score >= CONFIDENT_THRESHOLD:
        return {"answer": best_entry["answer"], "confident": True, "category": best_entry["category"]}
    if best_entry and best_score >= WEAK_THRESHOLD:
        return {"answer": best_entry["answer"], "confident": False, "category": best_entry["category"]}
    return {"answer": None, "confident": False, "category": None}


def categories(signed_in: bool = True) -> list[str]:
    """Every distinct category, in first-seen order - for both the "browse
    topics" menu and the no-match fallback's topic list. Trimmed to
    PRE_LOGIN_CATEGORIES when the visitor isn't signed in yet, since the
    floating widget shows on the public pages too (see app/routes.py's
    help_topics) and most categories only make sense once you've actually
    started using the app."""
    seen = []
    for entry in KNOWLEDGE_BASE:
        if entry["category"] not in seen:
            seen.append(entry["category"])
    if not signed_in:
        seen = [c for c in seen if c in PRE_LOGIN_CATEGORIES]
    return seen


def entries_for_category(category: str) -> list[dict]:
    """Every entry in this category, as {"id", "question", "answer"} for the
    "browse topics" drill-down - the displayed question is just the first
    (most natural-reading) phrasing of each entry, not every synonym phrase,
    since that list is meant to be skimmed as a menu, not a search index."""
    result = []
    for entry in KNOWLEDGE_BASE:
        if entry["category"] != category:
            continue
        q = entry["phrases"][0].strip()
        q = q[0].upper() + q[1:] if q else q
        if not q.endswith("?"):
            q += "?"
        result.append({"id": entry["id"], "question": q, "answer": entry["answer"]})
    return result


def get_entry(entry_id: str) -> dict | None:
    """One exact entry by its stable id, for rendering a clicked topic's
    answer deterministically - never re-run through the fuzzy scorer, so
    clicking a specific question always shows exactly that answer."""
    for entry in KNOWLEDGE_BASE:
        if entry["id"] == entry_id:
            return entry
    return None