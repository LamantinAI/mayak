# FILE: tests/template/test_readme_validator_count.py
# SUMMARY: Check the published count before bootstrap replaces the template README.
import re
from pathlib import Path

import pytest

_REPO_ROOT = Path(__file__).resolve().parents[2]

# Spelled-out counts README uses in prose, as far as any count here plausibly reaches.
_NUMBER_WORDS = {
    "eight": 8,
    "nine": 9,
    "ten": 10,
    "eleven": 11,
    "twelve": 12,
    "thirteen": 13,
    "fourteen": 14,
    "fifteen": 15,
    "sixteen": 16,
    "seventeen": 17,
    "eighteen": 18,
    "nineteen": 19,
    "twenty": 20,
}


# Verify the validator count README states matches the number of validators on disk.
# README says it twice, in prose, spelled out. Nothing regenerates README, so adding or
# removing a validator left both sentences confidently wrong — and this is the number a reader
# uses to decide whether the template's tax is worth paying, which the section above it now asks
# them to weigh.
class TestReadmeCountsTheValidatorsThatExist:
    @pytest.mark.unit
    def test_every_stated_validator_count_matches_the_scripts_directory(self) -> None:
        actual = len(list((_REPO_ROOT / "scripts").glob("validate_*.py")))
        readme = (_REPO_ROOT / "README.md").read_text(encoding="utf-8")
        counted: list[str] = []
        wrong: list[str] = []
        for match in re.finditer(r"\b([A-Za-z0-9-]+) validators\b", readme):
            word = match.group(1).lower()
            # Only a word that IS a count is checked. "the validators", "custom
            # validators" and "community validators" claim no number, and failing on them would
            # make an accurate sentence a red gate — the way to get a rule deleted. A count
            # written in a spelling this map does not hold is invisible instead, which the
            # assertion below catches as long as it is the only one in the file.
            value = int(word) if word.isdigit() else _NUMBER_WORDS.get(word)
            if value is None:
                continue
            counted.append(word)
            if value != actual:
                wrong.append(word)

        assert counted, (
            "README states no validator count this test can read. Either it stopped naming one, "
            f"or it names one in a spelling missing from _NUMBER_WORDS; scripts/ holds {actual}."
        )
        assert wrong == [], f"README says {wrong} validators; scripts/ holds {actual}."
