"""Resolve a form question: profile.yaml -> answer memory -> LLM (with memory examples) -> you."""
import difflib
import re
from datetime import date

import yaml

from src.core.llm import LLM, LLMUnavailable
from src.core.memory import GENERIC_EXP, AnswerMemory, keywords
from src.core.models import Answer, Field, JobDetail

SYSTEM = """You fill job application form questions on behalf of a candidate.
Rules:
- Answer ONLY from the candidate profile and resume provided. Never invent skills, employers or years.
- If options are given, "value" must be exactly one of the options (for checkbox kind: comma-separated options).
- "Do you / Have you / Are you" questions are Yes or No. Never answer them with a number of years or a URL.
- "How many years" is a number. "Which of A or B" must name only a skill that is on the profile or resume.
  If it also asks how many years, answer like "React, 2 years" — never a bare number.
- GitHub, LinkedIn, a portfolio, email and phone answer only a question that asks for that link or address.
  "GitHub Copilot" is not a request for the GitHub URL.
- Numeric questions (years, CTC, notice days): return just the number.
- Keep text answers short (one line) unless the question asks for a description.
- PAST ANSWERS are the candidate's own answers to earlier forms: follow them for the same or similar
  questions (same facts, same style). They override guesses.
- If the information is not in the profile/resume/past answers, return an empty value and confidence below 0.5.
Return JSON: {"value": "<answer>", "confidence": <0..1>}"""


def _too_generic(key: str, label: str) -> bool:
    """'years of experience' must not answer 'Years of Rust experience'."""
    lk, kk = keywords(label), keywords(key)
    if not lk & {"year", "experience"}:
        return False
    return kk <= GENERIC_EXP and bool(lk - GENERIC_EXP - kk)


def _words(text: str) -> set[str]:
    return set(re.sub(r"[^a-z0-9 ]+", " ", text.lower()).split())


def _numeric_option(value: str, options: list[str]) -> str | None:
    """'2' -> '1-3 years' / '2+ years' / 'Less than 3'; '30' -> '15-30 days'."""
    try:
        v = float(value.strip().split()[0])
    except (ValueError, IndexError):
        return None
    best = None
    for opt in options:
        nums = [float(n) for n in re.findall(r"\d+(?:\.\d+)?", opt)]
        low = opt.lower()
        if len(nums) >= 2 and nums[0] <= v <= nums[1]:
            return opt
        if len(nums) == 1:
            n = nums[0]
            if ("+" in opt or "more" in low or "above" in low or "over" in low) and v >= n:
                best = opt
            elif ("less" in low or "under" in low or "below" in low or "<" in opt) and v < n:
                best = best or opt
            elif v == n:
                return opt
    return best


def _closest_option(value: str, options: list[str]) -> str | None:
    if not options:
        return value
    for opt in options:
        if opt.strip().lower() == value.strip().lower():
            return opt
    yes = next((o for o in options if o.strip().lower() == "yes"), None)
    no = next((o for o in options if o.strip().lower() == "no"), None)
    v = value.strip().lower().rstrip(".!")
    if yes and v in {"y", "yeah", "yep", "sure", "ok", "okay", "both", "true", "agree", "i agree", "of course"}:
        return yes
    if no and v in {"n", "nope", "false", "never", "not really", "na", "n/a"}:
        return no
    numeric = _numeric_option(value, options)
    if numeric:
        return numeric
    match = difflib.get_close_matches(value, options, n=1, cutoff=0.6)
    if match:
        return match[0]
    vw = {w[:6] for w in re.findall(r"[a-z]{4,}", value.lower())}   # "Bachelor of Engineering" ~ "Bachelor's Degree"
    hits = [o for o in options if vw & {w[:6] for w in re.findall(r"[a-z]{4,}", o.lower())}]
    return hits[0] if len(hits) == 1 else None


# built-in profile keys that also appear inside unrelated questions ("Name of your college",
# "Why this company?") — they only answer short field labels
AMBIGUOUS_BUILTIN = {"name", "company", "organization", "location", "city", "website", "portfolio",
                     "job title", "current title", "current employer", "full name"}

# Contact fields. "github" must answer "GitHub URL", not "GitHub Copilot".
IDENTITY_KEYS = {"github", "linkedin", "linkedin profile", "website", "portfolio", "email",
                 "phone", "phone number", "mobile", "mobile phone number"}
CONTACT_MODIFIERS = {
    "your", "my", "our", "the", "a", "an", "please", "kindly", "share", "provide", "enter",
    "paste", "give", "add", "me", "of", "to", "for", "and", "or", "link", "url", "profile",
    "handle", "username", "id", "address", "account", "page", "number", "portfolio", "website",
    "email", "phone", "mobile", "what", "is", "whats", "type", "mention", "write", "fill",
    "work", "personal", "professional", "primary", "current", "official", "company", "contact",
    "regarding", "this", "application", "job", "valid", "active", "public", "full", "preferred",
    "updated", "latest",
}
# Words that describe a category, not a technology the candidate must have.
TOPIC_WORDS = {
    "frontend", "backend", "fullstack", "framework", "library", "language", "database", "tool",
    "coding", "development", "software", "technology", "stack", "programming", "web", "system",
    "application", "service", "platform", "office", "part", "domain", "hands", "handson",
    "using", "worked", "working", "knowledge", "exposure", "familiar", "proficiency", "strong",
}
SKILL_QUESTION = {"experience", "year", "worked", "familiar", "knowledge", "proficient",
                  "proficiency", "exposure", "using", "hands"}
YES_NO_START = re.compile(
    r"^\s*(do|does|did|have|has|are|is|was|were|can|could|will|would|should)\b", re.I)
HOW_MANY = re.compile(r"\b(how many|how much|how long|number of|no\. of)\b", re.I)
WHICH = re.compile(r"\bwhich\b", re.I)
YEARS_WORD = re.compile(r"\b(how many|how long|how much|years?|yrs)\b", re.I)


def _is_yes_no(label: str) -> bool:
    """'Do you have experience with SQL?' — not 'How many years do you have?'."""
    if HOW_MANY.search(label):
        return False
    return bool(YES_NO_START.search(label.strip()))


def _asks_years(label: str) -> bool:
    return bool(YEARS_WORD.search(label))


def _is_url(value: str) -> bool:
    return bool(re.match(r"https?://", value.strip(), re.I))


def _is_bare_number(value: str) -> bool:
    return bool(re.fullmatch(r"\d+(?:\.\d+)?", value.strip()))


def _mentioned_as_example(token: str, label: str) -> bool:
    return bool(re.search(
        rf"\b(such as|like|including|e\.g\.|eg\.|for example)\b.{{0,80}}\b{re.escape(token)}\b",
        label, re.I))


def _question_wants_identity(key: str, label: str) -> bool:
    """A contact key matches 'Your GitHub URL', not a sentence that merely names the brand."""
    if key not in IDENTITY_KEYS:
        return True
    if _is_yes_no(label) or _mentioned_as_example(key.split()[0], label):
        return False
    extra = _words(label) - _words(key) - CONTACT_MODIFIERS
    return not extra or extra <= {"what", "is"}


def _profile_value_fits(key: str, label: str, value: str) -> bool:
    if not _question_wants_identity(key, label):
        return False
    # A years-count or a link never answers "Do you / Have you / Are you ...?"
    if _is_yes_no(label) and (_is_url(value) or _is_bare_number(value)):
        return False
    # "Which framework, and how many years?" must name the framework, not just "2".
    if WHICH.search(label) and _is_bare_number(value):
        return False
    return True


def _any_of(label: str) -> bool:
    low = label.lower()
    return "and/or" in low or bool(re.search(r"\bor\b", low))


def _options_are_numeric(options: list[str]) -> bool:
    return bool(options) and all(re.search(r"\d", o) for o in options)


NOTICE_Q = re.compile(r"notice|join|joining|last working|\blwd\b|relieving|serving|available to start|"
                      r"start date|availability|earliest.*start|when can you start", re.I)
BUYOUT_Q = re.compile(r"buy ?out|negotiable|reason|why", re.I)


def _notice_option(days: int, immediate: bool, options: list[str]) -> str | None:
    """Pick 'Immediate' / '15 days or less' / '15 - 30 Days' / '1 Month' ... for `days` left."""
    if immediate:
        hit = next((o for o in options if re.search(r"immediate|serving|0\s*-\s*15|less than 15|"
                                                     r"15 days or less|within 15|upto 15|up to 15", o, re.I)), None)
        if hit:
            return hit
    best, shortest = None, None
    for o in options:
        low = o.lower()
        nums = [int(n) for n in re.findall(r"\d+", low)]
        scale = 30 if "month" in low else 7 if "week" in low else 1
        nums = [n * scale for n in nums]
        if not nums:
            continue
        if re.search(r"less|below|within|upto|up to|or less|under", low):
            lo, hi = 0, max(nums)
        elif re.search(r"more|above|over|\+", low):
            lo, hi = max(nums), 10 ** 4
        elif len(nums) >= 2:
            lo, hi = nums[0], nums[1]
        else:
            lo, hi = 0 if nums[0] <= 15 else nums[0] - 14, nums[0]
        if lo <= days <= hi and (best is None or hi - lo < best[0]):
            best = (hi - lo, o)
        if shortest is None or lo < shortest[0]:
            shortest = (lo, o)
    if best:
        return best[1]
    return shortest[1] if shortest and days < shortest[0] + 15 else None   # nothing shorter offered


class AnswerEngine:
    def __init__(self, profile: dict, resume_text: str, llm: LLM | None):
        self.profile = profile
        self.resume_text = resume_text[:12000]
        self._resume_lc = resume_text.lower()
        self.llm = llm
        self.memory = AnswerMemory()

    def resolve(self, f: Field, detail: JobDetail, use_llm: bool = True) -> Answer | None:
        notice = self._from_notice(f)
        if notice:
            return notice           # computed from experience.last_working_day — beats old saved answers
        mem = self._from_memory(f)
        if mem and mem.confidence >= 0.9:
            return mem              # your latest answer to this exact question wins
        ans = self._from_profile(f) or self._from_skill_years(f)
        if ans:
            return ans
        llm = self._from_llm(f, detail) if use_llm else None
        if mem and (not llm or llm.confidence < mem.confidence):
            return mem              # close (not exact) memory match: proposed, you confirm
        return llm

    def _from_notice(self, f: Field) -> Answer | None:
        """Notice / joining questions from experience.last_working_day (YYYY-MM-DD), so the answer is
        right on every day: days left until then, 'Immediate' in the last week, the exact date."""
        lwd = (self.profile.get("experience") or {}).get("last_working_day")
        label = f.label.lower()
        if not lwd or not NOTICE_Q.search(label) or BUYOUT_Q.search(label):
            return None
        try:
            last = lwd if isinstance(lwd, date) else date.fromisoformat(str(lwd))
        except ValueError:
            return None
        days = max(0, (last - date.today()).days)
        immediate = days <= int((self.profile.get("experience") or {}).get("immediate_within_days", 7))
        long_date = last.strftime("%d %B %Y")
        yes_no = {o.strip().lower(): o for o in f.options}
        is_yes_no = f.options and set(yes_no) <= {"yes", "no"}

        def yn(flag: bool) -> Answer | None:
            v = yes_no.get("yes" if flag else "no") if is_yes_no else ("Yes" if flag else "No")
            return Answer(v, 0.95, "profile") if v else None

        if re.search(r"last working|\blwd\b|relieving|release date|exit date", label):
            if f.kind == "date":
                value = last.isoformat()
            elif re.search(r"dd\s*/\s*mm", label):
                value = last.strftime("%d/%m/%Y")
            elif re.search(r"dd\s*-\s*mm", label):
                value = last.strftime("%d-%m-%Y")
            else:
                value = long_date
            return Answer(_closest_option(value, f.options) or value, 0.95, "profile")
        if re.search(r"immediate", label):
            return yn(immediate)
        within = re.search(r"within\s+(\d+)\s*(day|week|month)", label)
        if within and (is_yes_no or f.kind in ("radio", "checkbox")):
            n = int(within.group(1)) * {"day": 1, "week": 7, "month": 30}[within.group(2)]
            return yn(days <= n)
        if re.search(r"serving|currently.*notice", label) and (is_yes_no or f.kind in ("radio",)):
            return yn(days > 0)
        if f.options and not is_yes_no:
            value = _notice_option(days, immediate, f.options)
            return Answer(value, 0.95, "profile") if value else None
        if re.search(r"in days|how many days|no\.? of days|number of days|\(days\)", label):
            return Answer(str(days), 0.95, "profile")
        if re.search(r"serving|currently working", label):
            return Answer(f"Serving notice period — last working day {long_date}", 0.95, "profile")
        if re.search(r"notice period", label) and f.kind == "number":
            return Answer(str(days), 0.95, "profile")
        text = ("Immediate joiner" if immediate else f"{days} days") + f" (last working day {long_date})"
        return Answer(text if f.kind != "number" else str(days), 0.95, "profile")

    def profile_answer(self, f: Field) -> Answer | None:
        return self._from_profile(f)

    def remember(self, f: Field, value: str, source: str = "user"):
        self.memory.add(f.label, value, f.kind, f.options, source)

    def _builtin_answers(self) -> dict:
        """Standard contact fields derived from profile.personal / experience."""
        p = self.profile.get("personal") or {}
        e = self.profile.get("experience") or {}
        name = (p.get("full_name") or "").split()
        return {
            "name": p.get("full_name"), "full name": p.get("full_name"),
            "first name": name[0] if name else "", "last name": name[-1] if len(name) > 1 else "",
            "given name": name[0] if name else "", "family name": name[-1] if len(name) > 1 else "",
            "surname": name[-1] if len(name) > 1 else "",
            "email": p.get("email"), "phone": p.get("phone"), "mobile": p.get("phone"),
            "phone number": p.get("phone"), "mobile phone number": p.get("phone"),
            "linkedin": p.get("linkedin_url"), "linkedin profile": p.get("linkedin_url"),
            "github": p.get("github_url"), "website": p.get("github_url"), "portfolio": p.get("github_url"),
            "city": p.get("current_city"), "location": p.get("current_city"),
            "current company": e.get("current_company"), "company": e.get("current_company"),
            "current employer": e.get("current_company"), "organization": e.get("current_company"),
            "current title": e.get("current_title"), "job title": e.get("current_title"),
        }

    def _number_hides_unknown_skill(self, label: str, value: str) -> bool:
        """'2' for Java does not answer 'years with Java and COBOL'."""
        if not _is_bare_number(value) or _any_of(label) or not re.search(r"\band\b", label, re.I):
            return False
        known, unknown = self._mentioned_skills(label)
        return bool(known and unknown)

    def _from_profile(self, f: Field) -> Answer | None:
        label_words = _words(f.label)
        best = None
        builtin = self._builtin_answers()
        answers = {**builtin, **(self.profile.get("answers") or {})}
        short_label = len(re.findall(r"[a-z]+", f.label.lower())) <= 3   # "Company", "Current company name"
        for key, value in answers.items():
            if value in ("", None):
                continue
            if key in AMBIGUOUS_BUILTIN and key not in (self.profile.get("answers") or {}) and not short_label:
                continue        # "company" must not answer "Why do you want to work at a fintech company?"
            if not _profile_value_fits(key, f.label, str(value)):
                continue        # github URL must not answer "Have you used GitHub Copilot?"
            if self._number_hides_unknown_skill(f.label, str(value)):
                continue        # "years of Java" must not answer "Java and COBOL"
            rank = (len(_words(key)), len(key))  # most specific key wins
            if (_words(key) <= label_words and not _too_generic(key, f.label)
                    and (best is None or rank > best[0])):
                best = (rank, str(value))
        if not best:
            return None
        value = _closest_option(best[1], f.options)
        return Answer(value, 0.95, "profile") if value else None

    def _known_skill_words(self) -> dict[str, str]:
        """token -> display name. 'golang' and 'go' both point at the skill 'Go'."""
        out: dict[str, str] = {}
        for skill in self.profile.get("skills") or []:
            for token in keywords(str(skill)) or _words(str(skill)):
                out.setdefault(token, str(skill))
        return out

    def _mentioned_skills(self, label: str) -> tuple[list[str], list[str]]:
        """Skills the question names, in the order written: (on the profile/resume, not on either)."""
        low = label.lower()
        spans: list[tuple[int, int, str]] = []
        for skill in sorted((self.profile.get("skills") or []), key=len, reverse=True):
            pat = rf"(?<![a-z0-9+#]){re.escape(str(skill).lower())}(?![a-z0-9+#])"
            for m in re.finditer(pat, low):
                if any(not (m.end() <= a or m.start() >= b) for a, b, _ in spans):
                    continue
                spans.append((m.start(), m.end(), str(skill)))
        found: list[tuple[int, str]] = []
        seen: set[str] = set()
        blank = list(low)
        for start, end, skill in sorted(spans):
            if skill.lower() not in seen:
                seen.add(skill.lower())
                found.append((start, skill))
            for i in range(start, end):
                blank[i] = " "
        by_token = self._known_skill_words()
        unknown: list[str] = []
        for token in keywords("".join(blank)) - GENERIC_EXP - TOPIC_WORDS:
            hit = re.search(rf"(?<![a-z0-9+#]){re.escape(token)}(?![a-z0-9+#])", low)
            if token in by_token:
                name = by_token[token]
            elif hit and re.search(rf"(?<![a-z0-9]){re.escape(token)}(?![a-z0-9])", self._resume_lc):
                name = label[hit.start():hit.end()]          # keep "Angular", not "angular"
            else:
                unknown.append(token)
                continue
            if name.lower() not in seen:
                seen.add(name.lower())
                found.append((hit.start() if hit else 10**6, name))
        found.sort()
        return [name for _, name in found], unknown

    def _years_for(self, skill_name: str) -> str:
        """Per-skill 'years experience react' when set, otherwise experience.skill_years."""
        skill_words = _words(skill_name)
        best: tuple[int, str] | None = None
        for key, value in (self.profile.get("answers") or {}).items():
            if not _is_bare_number(str(value)):
                continue
            kw = _words(key)
            if not ({"year", "years", "experience"} & kw):
                continue
            if skill_words and skill_words <= kw and (best is None or len(kw) > best[0]):
                best = (len(kw), str(value).strip())
        if best:
            return best[1]
        return str((self.profile.get("experience") or {}).get("skill_years", "")).strip()

    def _finish_skill(self, text: str, f: Field) -> Answer | None:
        if f.kind == "number":
            m = re.search(r"\d+(?:\.\d+)?", text)
            return Answer(m.group(0), 0.95, "profile") if m else None
        if f.options:
            mapped = _closest_option(text, f.options)
            if not mapped and "," in text:
                mapped = _closest_option(text.split(",")[0].strip(), f.options)
            return Answer(mapped, 0.95, "profile") if mapped else None
        return Answer(text, 0.95, "profile") if text else None

    def _named_skill_answer(self, names: list[str], with_years: bool) -> str:
        if with_years:
            parts = [f"{name} {self._years_for(name)} years" for name in names]
            if len({self._years_for(n) for n in names}) == 1:
                label = names[0] if len(names) == 1 else " and ".join(names)
                return f"{label}, {self._years_for(names[0])} years"
            return ", ".join(parts)
        return names[0] if len(names) == 1 else " and ".join(names)

    def _yes_no_answer(self, flag: bool, f: Field) -> Answer:
        word = "yes" if flag else "no"
        hit = next((o for o in f.options if o.strip().lower() == word), None)
        return Answer(hit or ("Yes" if flag else "No"), 0.95, "profile")

    def _from_skill_years(self, f: Field) -> Answer | None:
        """'How many years with Java?' -> the number. 'Do you have experience with SQL?' -> Yes.
        'Which of Angular or React, and how many years?' -> 'React, 2 years', never a bare 2
        and never Yes for a skill that is not on the profile."""
        exp = self.profile.get("experience") or {}
        years = exp.get("skill_years")
        if years is None or not (keywords(f.label) & SKILL_QUESTION):
            return None
        known, unknown = self._mentioned_skills(f.label)
        if not known and not unknown:
            return None                     # "total years of experience" -> profile / memory
        yes_no = _is_yes_no(f.label) and not _options_are_numeric(f.options)
        which = bool(WHICH.search(f.label))
        asks_years = _asks_years(f.label)
        ask_unknown = str(exp.get("unknown_skill_years", "ask")).lower() == "ask"

        # "Which, Angular or React?" names React. "Java and COBOL" is not all true, so it is not answered.
        if which or (_any_of(f.label) and unknown and known and not yes_no):
            if not known:
                return None if ask_unknown else self._finish_skill(str(exp.get("unknown_skill_years")), f)
            return self._finish_skill(self._named_skill_answer(known, asks_years or f.kind == "number"), f)

        if yes_no:
            covered = bool(known) and (not unknown or _any_of(f.label))
            if covered:
                return self._yes_no_answer(True, f)
            if ask_unknown:
                return None
            return self._yes_no_answer(False, f)

        if unknown and not _any_of(f.label):
            return None if ask_unknown else self._finish_skill(str(exp.get("unknown_skill_years")), f)
        if not known:
            return None if ask_unknown else self._finish_skill(str(exp.get("unknown_skill_years")), f)
        if asks_years or f.kind == "number":
            values = [self._years_for(name) for name in known]
            if len(set(values)) == 1:
                return self._finish_skill(values[0], f)
            return self._finish_skill(self._named_skill_answer(known, True), f)
        return self._finish_skill(self._named_skill_answer(known, False), f)

    def _from_memory(self, f: Field) -> Answer | None:
        entry, score = self.memory.find(f.label)
        if not entry or score < 0.65:
            return None
        value = _closest_option(entry.answer, f.options) if f.kind != "checkbox" else entry.answer
        if not value:
            return None
        self.memory.used(entry)
        # exact match -> auto-fill; close match -> shown to you with the remembered question
        return Answer(value, 0.9 if score >= 0.9 else round(0.5 + score * 0.3, 2),
                      "memory" if score >= 0.9 else f"memory~ “{entry.question[:50]}”")

    def _from_llm(self, f: Field, detail: JobDetail) -> Answer | None:
        if not self.llm:
            return None
        profile = {k: v for k, v in self.profile.items() if k != "answers"}
        past = "\n".join(f"Q: {e.question}\nA: {e.answer}" for e in self.memory.similar(f.label))
        user = (
            f"CANDIDATE PROFILE:\n{yaml.safe_dump(profile, sort_keys=False)}\n"
            f"RESUME:\n{self.resume_text}\n\n"
            f"PAST ANSWERS:\n{past or '(none yet)'}\n\n"
            f"JOB: {detail.job.title} at {detail.job.company}\n\n"
            f"QUESTION: {f.label}\nKIND: {f.kind}\nOPTIONS: {f.options or 'free text'}"
        )
        try:
            data = self.llm.json(SYSTEM, user)
        except LLMUnavailable:
            return None
        except Exception as e:
            print(f"  [llm error] {e}")
            return None
        value = str(data.get("value", "")).strip()
        confidence = float(data.get("confidence", 0) or 0)
        if f.kind != "checkbox":
            mapped = _closest_option(value, f.options)
            if mapped is None:
                return Answer(value, 0.0, "llm")
            value = mapped
        return Answer(value, confidence, "llm") if value else None
