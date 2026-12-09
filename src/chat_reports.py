"""Add the selected saved answer to the normal operational draft."""

from docx import Document


def append_turn(path, turn):
    doc = Document(str(path))
    doc.add_page_break()
    doc.add_heading("대화에서 선택한 업무 결과", level=1)
    doc.add_paragraph(turn["question"])
    doc.add_paragraph(turn["answer"])
    for row in turn.get("references", []):
        doc.add_paragraph(f"[{row['number']}] {row['source']} · PDF {row['page']}쪽")
        doc.add_paragraph(row["content"])
    comp = turn.get("comparison")
    if comp:
        doc.add_heading("기간별 실적 비교", level=2)
        for label, ctx in (("조회", comp["primary"]), ("비교", comp["other"])):
            doc.add_paragraph(
                f"{label} 기간  {ctx['start_time']} ~ {ctx['end_time']} UTC"
            )
        table = doc.add_table(rows=0, cols=5)
        table.style = "Table Grid"
        for values in [
            ["항목", "조회 기간", "비교 기간", "차이", "단위"],
            *comp["rows"],
        ]:
            for cell, value in zip(table.add_row().cells, values):
                cell.text = str(value)
    doc.save(str(path))
