# CAD Nesting Studio

CAD Nesting Studio runs locally as a single FastAPI app. It processes drawing ZIPs in the background and stores jobs, drawing records, and layouts in the SQLite database at `storage/cad_nesting.db`. The browser interface is served by the same app.

## Start on Windows

From the project folder, use Python 3.10 or later:

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
.\.venv\Scripts\python.exe -m uvicorn app.main:app --host 127.0.0.1 --port 8000
```

Open [CAD Nesting Studio](http://127.0.0.1:8000). On later runs, use just the last command. The app creates its storage directory and database at startup. To customize the storage folder or job limits, copy `.env.example` to `.env` and edit the settings before starting the app.

Tesseract is optional for OCR of text in scanned PDFs. To enable OCR, install the Tesseract executable and make it available on `PATH`. Scanned outlines still require manual verification.

The progress display shows the files currently being processed. Up to four drawings extract in parallel by default. Adjust `DRAWING_WORKERS` in `.env` to choose the number of workers per job. Dense vector PDF pages use an approximate outline that needs review. Drawings that exceed the per-file time limit are listed as failed so the remaining drawings can continue. Adjust `DRAWING_TIMEOUT_SECONDS` in `.env` if needed.

## Use the website

1. Choose or drop a ZIP containing PDF or DXF drawings, then select **Upload and process**. Existing jobs appear under **Saved jobs**. Keep the app running during processing. If the app stops after it has listed the archive's drawings, use **Retry failed files** to resume the interrupted drawings. If it stops before the files are listed, upload the ZIP again.
2. Open a drawing from the review list to inspect its outline and download its original. Fill in material, thickness, and quantity where needed. If the scale is unknown, enter a verified scale or a known physical dimension under **Part name and dimensions**. Confirm the outline and scale against the original when review is required, then save the drawing.
3. Enter the stock dimensions, clearance, kerf, and sheet edge margin, then select **Generate production sheets**. Components of the same material and thickness share sheets. Clearance is the free material between the kerf envelopes. The planner adds the full kerf to the gap between nominal contours and half the kerf at the sheet edge. **Material and rotation options** also accepts additional angles and alternative stock sizes. **Rotate parts freely through 360?** is on by default. The planner compares the selected angles with a full sweep (every 5? by default, adjustable down to 1?) and angles derived from straight edges. It tries several part orders, searches gaps using contour masks, and checks proposed moves against the vector shapes. It prefers fewer sheets, then a smaller combined bounding area, then less tilt. Finer steps increase processing time and memory use. The time budget limits the search, so the result may vary between runs. Disable free rotation to use only the selected angles. Alternative sizes are compared by parts placed and total stock area. Open an excluded drawing to see what needs review.
4. Use **Fit parts** for a close-up of the layout or **Fit sheet** to see the full stock. Scrap rate is the percentage of stock area left after subtracting placed part area, with holes counted as unused area. The preview shows the selected sheet's values and expandable job totals. The table below the drawing lists each placed part's outline, part number, thickness and quantity on that sheet. You can drag parts and the app checks the resulting positions against sheet boundaries and spacing.
5. **Download Excel** creates one worksheet per nesting drawing with its diagram and part table. **Download merged PDF** combines the drawings and tables in an A4 report. Individual sheet reports are also available. Use **Download 1:1 PDF** and print at actual size for full-size outlines.

**Delete job** removes its uploaded archive, retry files, drawing records, and nesting results. Drawing edits require a fresh layout before downloading updated sheets.

Readable drawings with missing or open outlines appear as **Closed outline missing**. You can review their drawing details and original file. Nesting requires a corrected drawing with a closed profile. Files that cannot be read or extracted within the time limit appear as failed.

PDF title blocks and bills of materials can supply plate thickness and per-assembly quantities. Check the source shown in the review notes and enter material grades or quantities that are missing or ambiguous. A matching DXF in the same folder takes precedence over the PDF as the cut profile.

Box and tube sizes report wall thickness and are excluded from flat-sheet nesting. PDF drawings of a plate with a raised threaded boss (a stepped side view, plus either a thread note such as `THREAD M8X1-6H` or concentric circles in the front view matching the boss width) are also excluded, as are purchased fasteners, hoses and hose clamps recognised by name. Flat plates that only have a tapped hole still nest. **Preview DXF layout** uses the displayed scale for unitless profiles and the same contour-based placement as production. It uses known thickness and quantity and leaves PDF export disabled.

The optimizer tries bottom-left and contour-contact positions and checks the actual outline and holes at every accepted placement. It compares placement orders within a time budget. DXF arcs and circles and PDF vector curves are carried through as curved drawing paths. Collision checks use a bounded curve tessellation with a corresponding allowance for clearance and sheet edges. Raster-derived previews and vector curves that cannot be reproduced from the source require a usable vector drawing for production. The A4 report uses scaled vector contours. The 1:1 PDF uses the same positions at full size. Kerf and clearance are placement allowances.

`MAX_ARCHIVE_FILES` defaults to 10,000. ZIP extraction uses parallel drawing workers, a per-drawing timeout, and archive size limits. `NESTING_TIMEOUT_SECONDS` defaults to 90 seconds per job. If the first search reaches that limit, the app returns an error instead of saving a partial layout.

## Tests

```powershell
.\.venv\Scripts\python.exe -m unittest discover -s tests -v
```

## Unreadable drawings

No drawing is ever marked failed because of its contents. A DXF is read with ezdxf's recovery mode if the normal reader rejects it, and a drawing that times out is retried once with a longer limit. Anything still unreadable is listed as "Needs review" with the reason, so you can enter its details by hand or exclude it from nesting.

## Fill missing details in bulk

Use **Set job defaults for missing details** in the sheet setup to enter a common material or verified DXF scale once. The app fills blank fields, skips excluded parts, and calculates DXF length and width from the closed outline. You can set `DEFAULT_DXF_SCALE_MM_PER_UNIT` and `DEFAULT_MATERIAL` in `.env` if they apply to future imports. For PDFs drawn 1:1 and printed at actual size, the scale is 0.352778 mm per point.

## What is read automatically from each drawing

For PDFs the app reads the title block:

- **Scale** from the `SCALE` cell (for example `1:1` or `1:2`). It is used only when the page is a standard ISO sheet (A0 to A4), and it is marked confirmed only when at least two printed dimensions (such as `85` and `30`) match the lengths of lines actually drawn on the sheet at that scale. An unconfirmed scale is still filled in but flagged for review.
- **Material** from the `MATERIAL` cell. `N/A`, `-` or an empty cell counts as not stated. Set `DEFAULT_MATERIAL` in `.env` (for example `DEFAULT_MATERIAL=Mild steel`) to apply one material to drawings that do not state one. It is blank by default, so nothing is assumed unless you choose it.
- **Thickness and quantity** from the title block stock size and the assembly bill of materials, as before.

DXFs with a single valid closed profile, known scale, material, thickness, and quantity can proceed automatically. Source notes and tiny endpoint repairs within tolerance do not require individual confirmation. Approximate PDF outlines, open boundaries, multiple separate outlines, and missing values still need attention.

A same-revision PDF in the same folder can supply a missing DXF material grade from its title block. The app can also verify a unitless DXF's scale when two perpendicular printed dimensions match the profile. PDF drawings that contain a bill of materials are shown as assembly references.
