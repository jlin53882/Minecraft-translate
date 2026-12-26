"""CI 分組涵蓋預設收集的測試，且每一項只選取一次。"""

from collections import Counter
from pathlib import Path
from unittest.mock import Mock

from tools.ci_pytest import GROUPS, group_for, pytest_collection_modifyitems


def test_ci_groups_cover_collection_once(request):
    # 對本次實際收集的項目逐組套用外掛，同時檢查漏跑及重複執行。
    if request.config.pluginmanager.hasplugin("tools.ci_pytest"):
        original = request.config._ci_unfiltered_items
    else:
        original = request.session.items
    combined = []
    for group in GROUPS:
        config = Mock()
        config.getoption.return_value = group
        items = original.copy()
        pytest_collection_modifyitems(config, items)
        combined.extend(items)
    assert Counter(combined) == Counter(original)


def test_ci_group_routing():
    cases = {
        "test_translation_db_quality_flags.py": "database",
        "test_printf_mapping_panel.py": "quality",
        "test_moddb_view.py": "moddb",
        "test_pipeline_one_click_dialog_behavior.py": "ui",
        "test_lm_view_characterization.py": "ui",
        "test_overlay_managed_deploy.py": "packs",
        "nested/test_new_feature.py": "core",
    }
    assert {group_for(Path(path)) for path in cases} == set(GROUPS)
    for path, expected in cases.items():
        assert group_for(Path(path)) == expected
