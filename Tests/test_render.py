"""Rendering is pure so it can be tested without driving a terminal."""
import cohortquery
from cohortquery.bioproject_rollup import CriterionCount, ProjectRow
from cohortquery.cli.render import (bioproject_choice_label, bioproject_columns,
                               bioproject_table_rows, bioproject_tsv, narrow_warning,
                               overlap_rows, parse_selection, preview_line)
from cohortquery.plan import CohortPreview


def _preview() -> CohortPreview:
    return CohortPreview(
        by_metadata_source={cohortquery.Source.SRA_METADATA: 380,
                            cohortquery.Source.METALOG_METADATA: 207},
        shared=175, union=412,
        by_profile_source={cohortquery.Source.SRA_TAXONOMY: 380,
                           cohortquery.Source.METALOG_METAPHLAN4_ALL: 228})


def test_the_preview_line_leads_with_the_cohort_size():
    """HLD C.0: one line, cohort size first, then per-family coverage."""
    line = preview_line(_preview())

    assert line.startswith("412 biosamples")
    assert "228" in line


def test_a_narrow_cohort_is_warned_about():
    """A plain threshold, not a model judgement -- 12 samples is usually a mistake
    the user wants to see before spending the expensive run()."""
    assert narrow_warning(CohortPreview(union=12)) is not None
    assert narrow_warning(_preview()) is None


def test_overlap_rows_name_the_winner_of_the_shared_partition():
    """The trust screen: the user must be able to see WHICH source won the samples
    that appear in both databases."""
    rows = overlap_rows(_preview(), winner=cohortquery.Source.METALOG_METADATA)

    labels = [row[0] for row in rows]
    assert "shared" in labels
    assert any("METALOG_METADATA" in str(row) for row in rows)


def _project_rows() -> list[ProjectRow]:
    return [
        ProjectRow("PRJEB18471", 665, (
            CriterionCount("IBD", 620, ("ibd_sam",)),
            CriterionCount("calprotectin measurement", 45, ("calprotectin_sam",)))),
        ProjectRow("PRJNA1045596", 436, (
            CriterionCount("IBD", 436, ("disease_status_sam",)),
            CriterionCount("calprotectin measurement", 0, ()))),
    ]


def test_bioproject_columns_lists_every_distinct_concept_once():
    columns = bioproject_columns(_project_rows())

    assert columns == ["IBD", "calprotectin measurement"]


def test_bioproject_table_rows_show_each_projects_own_standalone_counts():
    columns = bioproject_columns(_project_rows())

    rows = bioproject_table_rows(_project_rows(), columns)

    assert rows[0] == ("PRJEB18471", "665", "620 (ibd_sam)", "45 (calprotectin_sam)")
    assert rows[1] == ("PRJNA1045596", "436", "436 (disease_status_sam)", "0")


def test_bioproject_choice_label_summarizes_matched_criteria():
    label = bioproject_choice_label(_project_rows()[0])

    assert label.startswith("PRJEB18471 (665 biosamples)")
    assert "IBD: 620" in label
    assert "calprotectin measurement: 45" in label


def test_bioproject_choice_label_omits_criteria_that_did_not_match():
    label = bioproject_choice_label(_project_rows()[1])

    assert "calprotectin measurement" not in label


def test_the_tsv_holds_every_project_with_full_untruncated_values():
    rows = [ProjectRow("PRJNA1", 787, (
                CriterionCount("UC remission", 787,
                               ("remission", "ulceartive_colitis_remission_long_value")),)),
            ProjectRow("PRJNA2", 12, (CriterionCount("UC remission", 0, ()),))]

    lines = bioproject_tsv(rows, ["UC remission"]).splitlines()

    assert lines[0] == "project\tbiosamples\tUC remission"
    assert lines[1] == "PRJNA1\t787\t787 (remission, ulceartive_colitis_remission_long_value)"
    assert lines[2] == "PRJNA2\t12\t0"


def test_a_tab_inside_a_value_does_not_break_the_row():
    rows = [ProjectRow("PRJNA1", 5, (CriterionCount("IBD", 5, ("a\tb",)),))]

    lines = bioproject_tsv(rows, ["IBD"]).splitlines()

    assert len(lines) == 2
    assert lines[1].count("\t") == 3      # 2 column breaks + 1 tab kept inside the quoted cell


def test_a_selection_file_ignores_comments_blank_lines_and_whitespace():
    text = ("# kept by my agent\n"
            "PRJNA757573  # remission labels explicit\n"
            "\n"
            "   PRJNA578766\n")

    assert parse_selection(text) == ["PRJNA757573", "PRJNA578766"]


def test_an_empty_selection_file_selects_nothing():
    assert parse_selection("# nothing yet\n\n") == []
