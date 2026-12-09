# resumes/

Your resumes and the answers Claude uses when it fills in applications. Everything in
this folder except this README and `profile.example.md` is git-ignored, so none of it is
pushed to GitHub.

| File | What it is |
|---|---|
| `base.md` | Your master resume as plain Markdown. Claude tailors from this. It must hold everything true about you; Claude only rewords and reorders it, never adds to it. |
| `base.pdf` | The same resume as a PDF, uploaded when a tailored PDF can't be made. |
| `profile.md` | Contact details, links, work authorization, graduation date, and your answers to the usual screening questions. Copy `profile.example.md` to start. |
| `tailored/` | One tailored resume per posting, `<job id>-<company>.md` (and `.pdf` when pandoc is installed), written by `/apply`. |

Extra versions (for example `base-data.md` for data roles) are fine. Say which one to use
when you run `/apply`, or Claude picks the closest one.
