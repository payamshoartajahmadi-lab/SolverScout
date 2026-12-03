"""Agent data contract exercised through the real parser process."""

from zipfile import ZipFile

import pytest
from pypdf import PdfWriter
from pypdf.generic import DecodedStreamObject, DictionaryObject, NameObject

from p_mc_optimizer.agent.data import DataError, read_data


def read(path, **options):
    return read_data(path, path.name, options, 15, lambda: False)


def test_assignment_snapshot_paging_retains_lexical_values(tmp_path):
    path = tmp_path / "assignment_costs.csv"
    path.write_bytes(b"\xef\xbb\xbfworker,job1,job2,job3\nA,9,2,7\nB,6,4,3\nC,5,8,1\n")
    preview = read(path)
    assert preview["row_count"] == 3
    assert preview["rows"][0] == ["A", "9", "2", "7"]
    assert not preview["numeric_values_converted"]
    page = read(path, operation="read", offset=1, limit=1, columns=["worker", "job1"])
    assert page["rows"] == [["B", "6"]]
    assert page["next_offset"] == 2
    with pytest.raises(DataError) as error:
        read(path, columns=["capacity"])
    assert error.value.code == "MISSING_COLUMN"
    assert error.value.details["available_columns"] == ["worker", "job1", "job2", "job3"]


def test_delimiter_encoding_and_tsv(tmp_path):
    ambiguous = tmp_path / "mixed.csv"
    ambiguous.write_text("name,cost;weight\nA,2;3\n", encoding="utf-8")
    with pytest.raises(DataError) as error:
        read(ambiguous)
    assert error.value.code == "DELIMITER_AMBIGUOUS"
    ambiguous.write_bytes(b"col\n\xff\n")
    with pytest.raises(DataError) as error:
        read(ambiguous)
    assert error.value.code == "ENCODING_UNSUPPORTED"
    tab = tmp_path / "input.tsv"
    tab.write_text("name\tentry\nA\t001\nB\t\n", encoding="utf-8")
    table = read(tab)
    assert table["rows"] == [["A", "001"], ["B", ""]]
    assert table["column_schema"][1]["missing"] == 1


def test_json_and_line_paging(tmp_path):
    path = tmp_path / "items.json"
    path.write_text('[{"id":"A","cost":3},{"id":"B","available":true}]')
    data = read(path, operation="read")
    assert data["columns"] == ["id", "cost", "available"]
    assert data["rows"] == [["A", 3, None], ["B", None, True]]
    path.write_text('{"cost":1e999}')
    with pytest.raises(DataError) as error:
        read(path)
    assert error.value.code == "INVALID_NUMBER"
    markdown = tmp_path / "notes.md"
    markdown.write_text("سلام\nدوم\nسوم\n", encoding="utf-8")
    preview = read(markdown, operation="read", offset=1, limit=1)
    assert preview["lines"] == ["دوم"]
    assert preview["line_count"] == 3 and preview["next_offset"] == 2


def test_xlsx_cached_formula_never_recalculated(tmp_path):
    path = tmp_path / "costs.xlsx"
    base = "http://schemas.openxmlformats.org"
    main = f"{base}/spreadsheetml/2006/main"
    rel = f"{base}/officeDocument/2006/relationships"
    with ZipFile(path, "w") as archive:
        archive.writestr("xl/workbook.xml", f'<workbook xmlns="{main}" xmlns:r="{rel}"><sheets>'
                         '<sheet name="Costs" sheetId="1" r:id="rId1"/></sheets></workbook>')
        archive.writestr("xl/_rels/workbook.xml.rels",
                         f'<Relationships xmlns="{base}/package/2006/relationships">'
                         f'<Relationship Id="rId1" Type="{rel}/worksheet" Target="worksheets/sheet1.xml"/>'
                         '</Relationships>')
        archive.writestr("xl/worksheets/sheet1.xml", f'<worksheet xmlns="{main}"><sheetData>'
                         '<row r="1"><c r="A1" t="inlineStr"><is><t>name</t></is></c>'
                         '<c r="B1" t="inlineStr"><is><t>cost</t></is></c></row>'
                         '<row r="2"><c r="A2" t="inlineStr"><is><t>A</t></is></c>'
                         '<c r="B2"><f>1+1</f><v>27</v></c></row>'
                         '<row r="3"><c r="A3" t="inlineStr"><is><t>B</t></is></c>'
                         '<c r="B3"><f>1+2</f></c></row></sheetData></worksheet>')
    data = read(path, sheet="Costs")
    assert data["rows"] == [["A", 27], ["B", None]]
    assert data["cached_formula_values"] == data["missing_formula_cache"] == 1
    assert not data["formula_evaluation"]
    with pytest.raises(DataError) as error:
        read(path, sheet="Absent")
    assert error.value.code == "MISSING_SHEET"


def test_text_pdf_then_ocr_required(tmp_path):
    path = tmp_path / "notes.pdf"
    writer = PdfWriter()
    page = writer.add_blank_page(width=100, height=100)
    font = DictionaryObject({NameObject("/Type"): NameObject("/Font"),
                             NameObject("/Subtype"): NameObject("/Type1"),
                             NameObject("/BaseFont"): NameObject("/Helvetica")})
    page[NameObject("/Resources")] = DictionaryObject({
        NameObject("/Font"): DictionaryObject({NameObject("/F1"): font})})
    contents = DecodedStreamObject()
    contents.set_data(b"BT /F1 10 Tf 10 50 Td (notes) Tj ET")
    page.replace_contents(contents)
    writer.write(path)
    assert read(path, operation="read")["lines"] == ["notes"]
    blank = PdfWriter()
    blank.add_blank_page(width=100, height=100)
    blank.write(path)
    with pytest.raises(DataError) as error:
        read(path)
    assert error.value.code == "OCR_REQUIRED"


def test_data_process_deadline_cancellation_and_no_executable_upload(tmp_path):
    path = tmp_path / "code.py"
    path.write_text("raise RuntimeError('should never run')\n")
    with pytest.raises(DataError, match="پسوند"):
        read(path)
    with pytest.raises(DataError) as error:
        read_data(path, path.name, {}, 5, lambda: True)
    assert error.value.status == "cancelled"
    with pytest.raises(DataError) as error:
        read_data(path, path.name, {}, 0.0001, lambda: False)
    assert error.value.status in {"timed_out", "rejected"}
