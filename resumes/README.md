# resumes/

Your resumes and the facts Claude uses when it tailors resumes and cover letters. Everything in
this folder except this README and `profile.example.md` is git-ignored, so none of it is
pushed to GitHub.

| File | What it is |
|---|---|
| `base.tex` or `base.md` | Your master resume. Claude tailors from this. It must hold everything true about you; Claude only rewords, reorders and leaves things out, never adds. |
| `base.pdf` | The same resume as a PDF, uploaded when a tailored PDF can't be built. |
| `base-<version>.tex` / `.md` (+ `.pdf`) | Optional extra versions, e.g. `base-data.tex`, `base-swe.tex`. |
| `profile.md` | Contact details, links, work authorization, graduation date, and your answers to the usual screening questions. Copy `profile.example.md` to start. |
| `tailored/` | One tailored resume per posting, `<job id>-<company>.tex` or `.md`, plus its PDF, written by `/tailor`, plus `<job id>-<company>-cover.md` (the cover letter). |

## Which format

**LaTeX (`.tex`) is the best choice** if you want a polished PDF. Claude edits only the
text (bullets, skills, section order) and leaves your template's layout alone, then builds
the PDF and checks it's still one page. Install a LaTeX engine once:

```bash
sudo apt install texlive-latex-extra texlive-fonts-recommended poppler-utils   # pdflatex + pdfinfo
```

Most student templates (Jake's Resume and similar on Overleaf) work as is. Download the
`.tex` from Overleaf and save it as `resumes/base.tex`. If it uses a separate `.cls` file,
put that in `resumes/` too.

**Markdown (`.md`)** is fine if you don't have a LaTeX resume. The PDF `pandoc` makes from
it is plain, so keep a nicely formatted `base.pdf` next to it as the fallback.

Editing a PDF or Word file directly isn't supported: their layout breaks when text
changes length.

## Versions

Name each one `base-<version>`, where `<version>` is a short word for the kind of role:
`base-data.tex`, `base-swe.tex`, `base-it.tex`. `base` is the default.

- `/tailor 5 data` uses `base-data` for every posting.
- `/tailor 5` lets Claude pick per posting by matching the role to the version names and
  contents, falling back to `base`. The final table says which one it used.
