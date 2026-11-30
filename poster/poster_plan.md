# Poster plan and design notes

## Format decision
- **Format:** HTML/CSS source (`a2_poster.html`) printed to PDF with headless Chrome.
- **Reason:** fully offline, vector text, exact `@page size: A2`, easy edits without proprietary tools.
- **Orientation:** A2 portrait, 420 × 594 mm (landscape would be 594 × 420 mm).
- **Output:** `final_a2_academic_poster.pdf`, `preview.png`, editable `a2_poster.html`.

## Narrative structure
1. Header: title, subtitle, repo/branch tag, status badge.
2. Pipeline strip: `M1 crawl/export → M2 BibTeX → E1 candidate pool → M3 decisions → ground truth`.
3. Left column: problem + research questions + data foundation.
4. Middle column: E1 method + heuristic policy + manual protocol.
5. Right column: verified scale table + decision mix + evaluation design.
6. Full-width synthesis band: decision funnel, split trust, risks and mitigations.
7. Bottom band: contributions, limitations, next steps, repo/text link.

## Visual system
- Palette: deep navy `#10243a`, teal `#0f8b8d`, amber `#d99a2b`, light gray `#f4f6f8`.
- Type: Arial/Helvetica sans-serif; title 32 pt, section headings 15 pt, body 13.2 pt, captions 10 pt.
- Components: numbered cards, thin rule dividers, metric tiles, stacked decision bar, two-column tables.
- Spacing: 10 mm page margin, 5 mm gutter, 4.5 mm card padding; largest internal gap after layout fix ~14 mm.
- Accessibility: dark text on light backgrounds, no color-only meaning, labels on every chart segment.

## Acceptance checklist
- [x] A2 portrait, 300 dpi intent (vector text; raster preview 150 dpi)
- [x] Fonts embedded by Chrome PDF writer; no external assets
- [x] Every claim traceable to `poster/research_brief.md`
- [x] No secrets, private Drive paths, or debug artifacts
- [x] Manual/auto separation and quota rule stated accurately
- [x] Limitations and “quality pending” stated explicitly
- [ ] Group review and final issue comment with file links

## Regeneration
```powershell
& 'C:\Program Files\Google\Chrome\Application\chrome.exe' --headless --disable-gpu --no-pdf-header-footer --print-to-pdf='D:\khdl_2\arXiv\poster\final_a2_academic_poster.pdf' 'D:\khdl_2\arXiv\poster\a2_poster.html'
python -c "import fitz; d=fitz.open(r'D:\khdl_2\arXiv\poster\final_a2_academic_poster.pdf'); p=d[0]; print(p.rect, d.page_count)"
```
