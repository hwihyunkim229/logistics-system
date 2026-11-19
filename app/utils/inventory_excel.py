import unicodedata

from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.utils import get_column_letter


HEADER_FILL = PatternFill("solid", fgColor="1F4E78")
HEADER_FONT = Font(color="FFFFFF", bold=True)


def _display_width(value):
    """Estimate the width Excel needs, counting Korean/CJK as double width."""
    text = "" if value is None else str(value)
    return sum(
        2 if unicodedata.east_asian_width(character) in {"W", "F", "A"} else 1
        for character in text
    )


def format_inventory_sheet(sheet, *, quantity_headers=(), enable_filter=True):
    """Apply the common readable layout used by inventory downloads."""
    sheet.freeze_panes = "A2"
    if enable_filter:
        sheet.auto_filter.ref = sheet.dimensions
    sheet.row_dimensions[1].height = 24

    for cell in sheet[1]:
        cell.fill = HEADER_FILL
        cell.font = HEADER_FONT
        cell.alignment = Alignment(horizontal="center", vertical="center")

    quantity_columns = {
        cell.column for cell in sheet[1] if cell.value in set(quantity_headers)
    }
    for row in sheet.iter_rows(min_row=2):
        for cell in row:
            cell.alignment = Alignment(horizontal="center", vertical="center")
            if cell.column in quantity_columns:
                cell.number_format = "#,##0"
        sheet.row_dimensions[row[0].row].height = 22

    for column_cells in sheet.columns:
        letter = get_column_letter(column_cells[0].column)
        max_length = max(
            _display_width(cell.value)
            for cell in column_cells
        )
        sheet.column_dimensions[letter].width = min(max(max_length + 2, 10), 40)


def merge_detail_groups(sheet, group_ranges, *, merge_columns):
    """Visually group each item while preserving LOT-level rows."""
    for start_row, end_row in group_ranges:
        if end_row <= start_row:
            continue
        for column in range(1, merge_columns + 1):
            sheet.merge_cells(
                start_row=start_row,
                start_column=column,
                end_row=end_row,
                end_column=column,
            )
            sheet.cell(start_row, column).alignment = Alignment(
                horizontal="center", vertical="center", wrap_text=True
            )
