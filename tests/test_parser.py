import sys, pathlib
sys.path.insert(0, str(pathlib.Path(__file__).parent.parent))
import bot
H = pathlib.Path(__file__).parent

def test_parse():
    s = bot.parse_results((H/"fixture_results.html").read_text())
    assert len(s["flights"]) == 1
    f = s["flights"][0]
    assert (f["number"], f["dep"], f["arr"]) == ("HY 70", "08:20", "09:30")
    assert [(x["name"], x["price"], x["left"], x["available"]) for x in f["fares"]] == [
        ("LITE", 563604, 9, True), ("SMART", 629140, 9, True), ("COMFORT", 694675, None, False)]
    assert s["student"] == []

def test_empty():
    assert bot.parse_results((H/"fixture_empty.html").read_text())["flights"] == []

def test_student_and_diff():
    base = (H/"fixture_results.html").read_text()
    old = bot.parse_results(base)
    new = bot.parse_results(base.replace("SMART", "SMART Talaba").replace("563 604", "500 000"))
    ch, al = bot.diff(old, new)
    assert al and "TALABA" in al[0]
    assert any("Narx" in c for c in ch)
    new2 = bot.parse_results(base.replace("</body>", '<label>Talaba chegirmasi <input type="checkbox" name="student"></label></body>'))
    assert new2["student"]

def test_no_false_student_from_scripts():
    h = (H/"fixture_results.html").read_text().replace("</body>", '<script>var student=1</script><input type="hidden" value="xSD50x"></body>')
    assert bot.parse_results(h)["student"] == []
