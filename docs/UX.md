# UX — Police Reference Assistant, prototype

Version 1.0, 2026-12-07. Binding for all PWA screens. Read with `SPEC.md` §13.
Where this file is silent, choose the plainest option and record it in `DECISIONS.md`.

The user is an officer on duty: often outdoors, often one-handed, often on a cheap Android
phone with weak data, sometimes under pressure. Every choice below serves that person.

---

## 1. Principles

1. **The source is the product.** Citations are always visible, never hidden behind a menu.
2. **One thing per screen.** One main action, placed where the thumb reaches (bottom half).
3. **Readable in sunlight.** High contrast by default, large text, no thin weights, no grey-on-grey.
4. **Plain words.** Short sentences an officer would say. No marketing tone, no jokes,
   no emoji, no exclamation marks, no "AI", "assistant magic", "Oops!" or "Something went wrong".
5. **Honest states.** The app always says what it is doing and what it could not do.
6. **Fast on weak networks.** Text first; images and audio only when asked.
7. **Neutral identity.** No Ghana Police Service logo, crest, colours or name styling until
   the Service approves it. The app name is a working title set in config (`APP_NAME`,
   default "CiteCheck").

---

## 2. Typography

**No default system font stack and no decorative or stylised fonts.** One deliberately
chosen family, self-hosted, built for legibility.

| Use | Font | Weight | Size (mobile) | Line height |
| --- | --- | --- | --- | --- |
| Body, answers, buttons | Atkinson Hyperlegible Next | 400 / 600 | 18 px | 1.5 |
| Headings | Atkinson Hyperlegible Next | 700 | 22 px | 1.3 |
| Small labels (citation chips, meta) | Atkinson Hyperlegible Next | 600 | 15 px (never below) | 1.3 |
| Section references, quotes' locators (e.g. "s.12(3), p.47") | Atkinson Hyperlegible Mono | 400 | 15 px | 1.3 |

Why this family: it was designed by the Braille Institute so similar characters
(1 l I, 0 O, rn m) cannot be confused, which matters for section numbers, durations and
names read quickly outdoors. Licensed under the SIL Open Font License.

Rules
- Self-host the WOFF2 files inside the PWA (cached by the service worker). **No call to
  Google Fonts or any font CDN** at runtime. Subset to Latin; target ≤ 60 KB total.
- `font-display: swap`; the fallback stack is a metric-matched `system-ui` only while loading.
- Use tabular figures (`font-variant-numeric: tabular-nums`) for numbers in answers and tables.
- No italics for emphasis in answers; verbatim quotes are set in a quote block (§4.4).
- No all-caps text except short status tags (e.g. `OFFLINE`), letter-spaced +0.04em.
- Respect the phone's font-size setting: all sizes in `rem`; layout must hold at 200% zoom.
- Record the exact font version and licence file in `DECISIONS.md` and ship `OFL.txt`.

---

## 3. Visual system

Colours as CSS tokens on `:root` with a dark theme. Default theme follows the phone; a
"High contrast" toggle forces maximum contrast.

| Token | Light | Dark | Use |
| --- | --- | --- | --- |
| `--bg` | #FFFFFF | #0F1115 | Page |
| `--surface` | #F3F4F6 | #1A1D23 | Cards, input |
| `--text` | #0B0C0E | #F5F6F7 | Body |
| `--text-muted` | #4A4F57 | #B4BAC3 | Meta only, never for answers |
| `--accent` | #0B5CAD | #6FB1FF | Mic button, links, citation chips |
| `--ok` | #1F7A3A | #5BD17F | Verified, online |
| `--warn` | #8A5A00 | #FFC857 | Limited verification, offline, slow network |
| `--danger` | #B3261E | #FF8A80 | Refusal border, errors, deactivated |

- All text ≥ 7:1 contrast against its background (WCAG AAA) for body and answers; ≥ 4.5:1
  minimum anywhere. Never signal meaning by colour alone: every coloured state also has an
  icon and words.
- Spacing scale 4 / 8 / 12 / 16 / 24 / 32 px. Corner radius 12 px. No shadows or gradients.
- Icons: one outline icon set (Lucide, self-hosted SVGs, MIT licence), 24 px, 2 px stroke,
  always paired with a text label on buttons.
- Tap targets ≥ 48 × 48 px with ≥ 8 px between them. The mic button is 88 px.
- Motion: only for state changes (≤ 150 ms); respect `prefers-reduced-motion`.

---

## 4. Screens (officer)

Layout is a single column. A fixed bottom bar holds the main action. Top bar: app name,
connection status tag, menu.

### 4.1 Invite and enrol (first run)

1. **Open link** → "Welcome. Confirm your details." Fields: service number, 6-digit code
   from the SMS. Button: "Continue".
2. **Register this phone** → "Use your fingerprint or screen lock to secure this app on
   this phone." Button: "Set up fingerprint". (Keycloak passkey page styled with the same
   tokens and font.)
3. **Install** → Android: "Tap Install to add the app to your home screen." with the
   browser's install prompt. iPhone: three numbered steps with icons (Share → Add to Home
   Screen → Add).
4. **Offline pack** → "Download the documents for use without signal (about 4 MB). Best
   on Wi-Fi." Buttons: "Download now" / "Later".
5. **How it works** → one screen, four short lines (§6.1), button "Start".

### 4.2 Home / Ask

- Centre: large mic button, label "Hold to ask". Below it: text field "Type a question".
- Above: up to 3 recent questions (own history) as tappable rows.
- Hold mic → full-width recording strip with live level bar and timer ("0:07 of 1:00").
  Release → transcript appears in the text field with "Send" and "Edit"; if confidence is
  low: "Check the words before sending."

### 4.3 Answer

Top: the question as asked (masked version if names were removed).

While working, show one line of progress text, updating in place:
"Searching the documents…" → "Checking the answer against the sources…"

Each sentence appears as it is verified, followed by its citation chips:
`[1] Police Handbook · s.12(3) · p.47`. Chips use the accent colour and mono locator.

Below the answer:
- "Sources" list repeating each chip with document title and edition date.
- Feedback row: "Helpful" · "Wrong" · "Incomplete" · "Unclear".
- Fixed footer (always): "Reference aid only. Verify with your supervisor for operational decisions."
- Speaker button "Read aloud" (auto-plays only if the question was asked by voice).

### 4.4 Source

Opened from a chip. Shows: document title, edition, section path, page.
The cited passage in a quote block (left border in accent, `--surface` background),
exact text, with the quoted words highlighted. Buttons: "Previous section",
"Next section", "View original page" (loads the page image only on tap; in low-data
mode shows its size first: "Page image, about 150 KB. Load?").

### 4.5 Refusal

Card with `--danger` left border and an info icon.
Text (exact): "I can't find this in the approved documents. Here are the closest sections I found:"
Then up to 3 section rows (title · section · page). Then: "Ask your supervisor if this
is urgent." Feedback row as in §4.3.

### 4.6 Offline search

Shown when offline or chosen from the menu. Search field "Search the documents".
Results: section path + first line, matched words highlighted. Tap opens §4.4 (text only).
Banner: `OFFLINE` tag + "Answers need signal. You can search and read the documents.
Questions you ask now will be answered when signal returns."

### 4.7 History

Own questions, last 30 days, newest first. Each row: question, outcome icon
(answered / not found / waiting), time. Tap re-opens the answer as it was given,
with the note "Answer from 3 Dec, documents may have changed since" if the corpus
version has changed.

### 4.8 Settings

Text size (system / large / larger) · High contrast on/off · Low-data mode (auto / on /
off) · Offline documents (size, last updated, "Update now", "Remove") · My devices (with
"Remove") · "How your questions are stored" (§6.2) · Terms of use · Sign out.

---

## 5. Screens (admin, curator, auditor)

Desktop-first, same font and tokens, denser layout (body 16 px).

| Screen | Contents |
| --- | --- |
| Documents | List with status, edition, pages, last published; "Upload" |
| Review | Page image left, extracted text right, flagged spans highlighted (low OCR confidence, number/time, clause gap, injection pattern); "Save correction"; "Approve" / "Reject" with note |
| Invitations | Form (service number, name, rank, unit, phone); list with status; SMS fallback reveal (§SPEC 9.1.7) |
| Users | Search; status; devices; "Deactivate" with reason (confirm dialog states the effect) |
| Feedback queue | Flagged answers (officer identity hidden for curators), error code picker, resolution |
| Stats (supervisor) | Counts, topics, refusal rate by unit. No question text anywhere |
| Investigation (auditor) | Case reference and reason required before any search; every view logged; banner "Your access is recorded" |

---

## 6. Wording

Write like a careful duty sergeant: short, direct, polite, no slang. British spelling.
Use "documents", not "knowledge base"; "answer", not "response"; "phone", not "device"
in officer screens.

### 6.1 "How it works" (first run)
- "Answers come only from the approved police documents."
- "Every sentence shows where it comes from. Tap to read the source."
- "If the documents don't cover it, the app says so."
- "Your questions are stored securely and only read for investigations."

### 6.2 Fixed messages (use exactly)

| Situation | Text |
| --- | --- |
| Names removed | "Names and numbers were removed before your question was processed." |
| Limited verification | "Limited verification: one check is unavailable. Read the sources before relying on this." |
| Degraded (model down) | "Answers are unavailable right now. Here are the most relevant sections." |
| Slow network | "Slow connection. Showing text only." |
| Queued offline | "Saved. It will be answered when you have signal." |
| Queued answered | "Your saved question has been answered." |
| Rate limited | "Too many questions in a short time. Try again in a few minutes." |
| Deactivated | "This account is no longer active. Contact your station administrator." |
| Session locked | "Locked for your security. Use your fingerprint to continue." |
| Generic error | "That didn't work. Check your signal and try again." |
| Mic denied | "Microphone access is off. Allow it in your phone settings, or type your question." |
| Source no longer readable (history) | "This source is no longer available to you." |
| Storage cleared (iPhone) | "The offline documents were removed by your phone. Download them again on Wi-Fi." |
| Logging notice (settings) | "Every question is stored securely for accountability. Supervisors see only totals. Individual questions are read only for a formal investigation." |

### 6.3 Upload messages (curator screens and `make ingest`; owner-approved 2026-12-13)

| Situation | Text |
| --- | --- |
| Not a PDF | "This file is not a PDF. Upload a PDF." |
| Over 200 MB | "This file is larger than 200 MB. Split or compress it, then upload again." |
| Encrypted | "This PDF is encrypted or password-protected. Upload an unprotected copy." |
| Damaged | "This PDF is damaged and cannot be read. Re-save or re-scan it, then upload again." |
| No pages | "This PDF has no pages." |
| Bulk manifest has errors | "nothing was ingested; fix the errors above and run again." (after the list of errors, each with its line and column) |

---

## 7. States checklist (every officer screen must handle)

Loading · empty · partial answer · full answer · refusal · limited verification · names
removed · degraded · offline · slow network · queued · error · rate limited · session locked
· deactivated · iPhone storage cleared.

---

## 8. Wireframes (layout guide, not visual design)

```
HOME                          ANSWER                         REFUSAL
┌──────────────────────┐      ┌──────────────────────┐       ┌──────────────────────┐
│ CiteCheck       ●ONL ≡│     │ ← How long can I hold │       │ ← Fuel price today?  │
│                       │     │   a suspect before... │       │┃ I can't find this in│
│  Recent               │     │ A person arrested must│       │┃ the approved docs.  │
│  • Arrest without...  │     │ be brought before a   │       │┃ Closest sections:   │
│  • Exhibits handling  │     │ court within 48 hours.│       │┃ • Handbook s.4 p.12 │
│                       │     │ [1 Constitution·Art14]│       │┃ • Handbook s.9 p.30 │
│       ( mic )         │     │ ...                   │       │ Ask your supervisor  │
│     Hold to ask       │     │ Sources  [1] [2]      │       │ if this is urgent.   │
│                       │     │ Helpful Wrong ...     │       │ Helpful Wrong ...    │
│ [ Type a question   ] │     │ Reference aid only... │       │ Reference aid only...│
└──────────────────────┘      └──────────────────────┘       └──────────────────────┘
```
("( mic )" marks the outline microphone icon. No emoji anywhere in the app.)

---

## 9. Accessibility and testing

- WCAG 2.2 AA minimum; AAA contrast for answer text.
- Screen reader: every button labelled; answer sentences and their citations read in order;
  live region announces "Answer ready" and refusals.
- Works at 320 px width and at 200% text size without horizontal scrolling.
- Test on: one low-end Android (2 GB RAM, Chrome), one mid Android, one iPhone (Safari),
  outdoors in daylight with the officer contact before M3 sign-off.
- Playwright screenshot tests for each officer screen in light, dark and high contrast.
