from pathlib import Path

from benchmarks.augmentation import cases, paired_summary, score


def test_case_generator_balanced_reproducible_and_distinct():
    a = cases(20,70)
    assert len(a) == 420
    assert len({x["id"] for x in a}) == 420
    assert a == cases(20,70) and a != cases(21,70)
    assert all(sum(c["family"]==f for c in a)==70 for f in {x["family"] for x in a})


def test_strict_scoring(tmp_path):
    a = dict(family="arithmetic",expected="411804")
    assert score(a,"411804",tmp_path)
    assert not score(a,"411804 is not correct",tmp_path)
    f = dict(family="file",expected="report-123")
    assert not score(f,"success",tmp_path)
    (tmp_path/"report.txt").write_text("report-123\n")
    assert not score(f,"success",tmp_path)
    (tmp_path/"report.txt").write_text("report-123")
    assert score(f,"",tmp_path)


def test_paired_summary_counts_rescues_losses_and_errors():
    def arm(success, seconds, error=None):
        return dict(success=success, seconds=seconds,error=error,provider_calls=1,token_usage=10)
    records = [{"arms":{"bare":arm(a,1), "idos":arm(b,2,"timeout" if not b else None)}}
               for a,b in [(True,True),(False,True),(False,True),(True,False)]]
    s = paired_summary(records)
    assert (s["n"],s["wins"],s["losses"],s["delta_pp"]) == (4,2,1,25)
    assert s["mean_latency_ratio"] == 2
    assert s["arm_metrics"]["idos"]["errors"] == 1
