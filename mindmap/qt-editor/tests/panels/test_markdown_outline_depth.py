"""验证 Markdown 大纲层级预设与手动展开、当前标题和视图恢复的配合。"""

import pytest
from mindmap_qt_editor.markdown.outline import MarkdownOutline


@pytest.fixture
def tree(qtbot):
    outline = MarkdownOutline(None)
    qtbot.addWidget(outline)
    outline.resize(320, 450)
    outline.show()
    return outline


def visible_titles(tree):
    """只遍历 Qt 当前可见的树行，折叠分支中的子项不会计入。"""
    tree.doItemsLayout()
    index = tree.model().index(0, 0)
    result = []
    while index.isValid():
        result.append(index.data())
        index = tree.indexBelow(index)
    return result


def test_menu_applies_all_six_levels_without_jumping(tree):
    titles = [f"第{n}层" for n in range(1, 7)]
    tree.set_headings([*enumerate(titles, 1), (2, "同级"), (1, "另一章")])
    actions = tree.depth_menu.actions()
    assert [a.text() for a in actions] == ["显示所有层", *[f"显示{n}层" for n in range(1, 7)]]
    assert tree.display_depth is None and actions[0].isChecked()
    jumps = []
    tree.jump.connect(jumps.append)
    tree.highlight(5)
    for depth in (1, 2, 3, 4, 5, 6, 2, None):
        action = actions[depth or 0]
        action.trigger()
        assert tree.display_depth == depth
        assert [a for a in actions if a.isChecked()] == [action]
        expected = titles[:depth] + ([] if depth == 1 else ["同级"]) + ["另一章"]
        assert visible_titles(tree) == expected
        assert tree.currentItem().text(0) == titles[(depth or 6) - 1]
    assert jumps == []


def test_skipped_heading_levels_and_manual_overrides(tree):
    headings = [(2, "概述"), (4, "原理"), (6, "示例"), (2, "附录"), (3, "表格")]
    tree.set_display_depth(2)
    tree.set_headings(headings)
    assert visible_titles(tree) == ["概述", "原理", "附录", "表格"]
    tree.topLevelItem(0).child(0).setExpanded(True)
    tree.topLevelItem(1).setExpanded(False)
    state = tree.capture_state()
    assert state == {"depth": 2, "collapsed": [3], "expanded": [1]}
    tree.set_headings([*headings, (4, "索引")])
    assert visible_titles(tree) == ["概述", "原理", "示例", "附录"]
    tree.depth_menu.actions()[2].trigger()
    assert visible_titles(tree) == ["概述", "原理", "附录", "表格"]
    tree.set_headings([])
    tree.restore_state(state)
    tree.set_headings(headings)
    assert visible_titles(tree) == ["概述", "原理", "示例", "附录"]


def test_restore_legacy_and_invalid_depth(tree):
    tree.restore_state({"collapsed": [0]})
    tree.set_headings([(1, "概述"), (2, "说明"), (3, "示例")])
    assert tree.display_depth is None and visible_titles(tree) == ["概述"]
    for depth in (True, 0, 7, "2"):
        tree.restore_state({"depth": depth, "collapsed": [None, False, -1]})
        assert tree.display_depth is None and visible_titles(tree) == ["概述", "说明", "示例"]
        with pytest.raises(ValueError):
            tree.set_display_depth(depth)
