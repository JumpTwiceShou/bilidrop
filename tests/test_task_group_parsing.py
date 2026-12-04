import json

from bilibili_drops_miner.utils import (
    _extract_json_object_for_variable,
    extract_bili_live_task_groups,
    parse_activity_time_window,
)


def test_json5_comments_quoted_braces_and_property_names_survive_minification():
    page = r"""<script>window.state = /* group */ ({
        // } !0 and quotes do not close this object
        undefined /* key */: !0, text: 'a\'b } !1 undefined',
        missing: undefined, list: [!1,], /* { */ n: 0x10,
    }); window.other = {stray: 1};</script>"""
    assert _extract_json_object_for_variable(page, "window.state") == {
        "undefined": True, "text": "a'b } !1 undefined",
        "missing": None, "list": [False], "n": 16,
    }


def test_live_state_skips_html_text_js_strings_comments_and_invalid_assignments():
    page = """<p>window.state={"bad":1}</p>
    <script>
      const example = 'window.state={"bad":2}';
      const template = `window.state={"bad":3}`;
      /* window.state={bad:4} */
      // window.state={bad:5}
      window.state = {broken:}; other.window.state = {bad:6};
    </script><script>window.state /* published */ = {good:!0};</script>"""
    assert _extract_json_object_for_variable(page, "window.state") == {"good": True}


def test_non_object_assignment_cannot_borrow_a_later_variable():
    html = '<script>window.__initialState = null; window.other = {'
    html += '"EraTasklistPc":[{"tasklist":[{"taskId":"other"}]}],"EvaTabs.Panel":[{}]}</script>'
    assert extract_bili_live_task_groups(html) == []


def test_malformed_legacy_component_does_not_discard_valid_sibling():
    state = {"EraTasklistPc": [{"tasklist": 1}, {"tasklist": [{"taskId": "ok"}]}],
             "EvaTabs.Panel": [{}, {}], "EvaTabs": {"unknown": True}}
    html = f"<script>window.__initialState={json.dumps(state)};</script>"
    assert extract_bili_live_task_groups(html) == [
        {"label": "任务组 2", "task_ids": ["ok"], "active": False}
    ]
    assert parse_activity_time_window("2026年2月31日 10:00-2026年3月2日 10:00") is None


def test_nested_panels_keep_their_own_tasks_and_time_windows():
    def component(name, props=None, *children):
        return {"name": name, "props": props or {}, "slots": [{"children": list(children)}]}

    def tasks(task_id):
        return component("EraTasklistPc", {"tasklist": [{"taskId": task_id}]})

    inner = component("EvaTabs.Panel", {"id": "nested"}, tasks("inner"),
                      component("EvaText", {"text": "2026年3月1日 10:00-2026年3月2日 10:00"}))
    outer = component("EvaTabs.Panel", {"id": "parent"}, tasks("outer"),
                      component("EvaTabs", {"activatedTabPanelId": "nested"}, inner))
    tree = component("EvaTabs", {"activatedTabPanelId": "parent"}, outer)
    groups = extract_bili_live_task_groups("window.__BILIACT_EVAPAGEDATA__=" + json.dumps(tree))
    assert [group["task_ids"] for group in groups] == [["outer"], ["inner"]]
    assert "start_at" not in groups[0]
    assert groups[1]["start_at"] == "2026-03-01T10:00:00+08:00"


def test_existing_initial_state_task_group_fixture() -> None:
    state = {
        "EraTasklistPc": [{"tasklist": [{"taskId": "a"}, {"taskId": "b"}]}],
        "EvaPositionBox": [{"left": 0, "top": 0}],
        "EvaTabs.Panel": [
            {
                "id": "today",
                "tabItem": {"tabItemProps": {"textContent": {"content": "今日"}}},
            }
        ],
        "EvaTabs": [{"activatedTabPanelId": "today"}],
    }
    html = f"<script>window.__initialState = {json.dumps(state)}</script>"
    assert extract_bili_live_task_groups(html) == [
        {"label": "今日", "task_ids": ["a", "b"], "active": True}
    ]


def test_current_nested_eva_activity_task_groups() -> None:
    state = {
        "layerTree": [
            {
                "name": "EvaLayoutContainer",
                "slots": [
                    {
                        "children": [
                            {
                                "name": "EvaTabs",
                                "props": {"activatedTabPanelId": "day-one"},
                                "slots": [
                                    {
                                        "children": [
                                            {
                                                "name": "EvaTabs.Panel",
                                                "props": {
                                                    "id": "day-one",
                                                    "tabItem": {
                                                        "tabItemProps": {
                                                            "textContent": {
                                                                "content": "DAY1观赛奖励"
                                                            }
                                                        }
                                                    },
                                                },
                                                "slots": [
                                                    {
                                                        "children": [
                                                            {
                                                                "name": "EraTasklistPc",
                                                                "props": {
                                                                    "tasklist": [
                                                                        {
                                                                            "taskId": "day-one-task"
                                                                        }
                                                                    ]
                                                                },
                                                                "slots": [],
                                                            }
                                                        ]
                                                    }
                                                ],
                                            },
                                            {
                                                "name": "EvaTabs.Panel",
                                                "props": {
                                                    "id": "day-two",
                                                    "tabItem": {
                                                        "activatedTabItemProps": {
                                                            "textContent": {
                                                                "content": "DAY2观赛奖励"
                                                            }
                                                        }
                                                    },
                                                },
                                                "slots": [
                                                    {
                                                        "children": [
                                                            {
                                                                "name": "EraTasklistPc",
                                                                "props": {
                                                                    "tasklist": [
                                                                        {
                                                                            "taskId": "day-two-task"
                                                                        }
                                                                    ]
                                                                },
                                                                "slots": [],
                                                            }
                                                        ]
                                                    }
                                                ],
                                            },
                                        ]
                                    }
                                ],
                            }
                        ]
                    }
                ],
            }
        ]
    }
    html = (
        "<script>window.__initialState={\"BaseInfo\":{}};"
        f"window.__BILIACT_EVAPAGEDATA__={json.dumps(state)};</script>"
    )

    assert extract_bili_live_task_groups(html) == [
        {
            "label": "DAY1观赛奖励",
            "task_ids": ["day-one-task"],
            "active": True,
        },
        {
            "label": "DAY2观赛奖励",
            "task_ids": ["day-two-task"],
            "active": False,
        },
    ]


def test_minified_javascript_activity_selects_current_dated_panel() -> None:
    html = """
    <script>
    window.__BILIACT_EVAPAGEDATA__={
      layerTree:[{
        name:"EvaTabs",
        props:{activatedTabPanelId:"day-two",enabled:!0,hidden:!1},
        slots:[{children:[
          {
            name:"EvaTabs.Panel",
            props:{
              id:"day-one",
              tabItem:{tabItemProps:{textContent:{content:"DAY1观赛奖励"}}}
            },
            slots:[{children:[
              {name:"EvaText",props:{content:"2026年7月29日 17:30-2026年7月30日 17:00"}},
              {name:"EraTasklistPc",props:{tasklist:[{taskId:"old-task"}]}}
            ]}]
          },
          {
            name:"EvaTabs.Panel",
            props:{
              id:"day-two",
              tabItem:{activatedTabItemProps:{textContent:{content:"DAY2观赛奖励"}}}
            },
            slots:[{children:[
              {name:"EvaText",props:{content:"2026年7月30日 17:30-2026年7月31日 17:00"}},
              {name:"EraTasklistPc",props:{tasklist:[{taskId:"current-task"}]}}
            ]}]
          }
        ]}]
      }],
      optionalValue:undefined
    };
    </script>
    """

    groups = extract_bili_live_task_groups(html)

    assert groups == [
        {
            "label": "DAY1观赛奖励",
            "task_ids": ["old-task"],
            "active": False,
            "start_at": "2026-07-29T17:30:00+08:00",
            "end_at": "2026-07-30T17:00:00+08:00",
        },
        {
            "label": "DAY2观赛奖励",
            "task_ids": ["current-task"],
            "active": True,
            "start_at": "2026-07-30T17:30:00+08:00",
            "end_at": "2026-07-31T17:00:00+08:00",
        },
    ]


def test_minifier_boolean_tokens_inside_strings_are_not_changed() -> None:
    html = """
    <script>
    window.__BILIACT_EVAPAGEDATA__={
      layerTree:[{
        name:"EraTasklistPc",
        props:{tasklist:[{taskId:"literal-!0-!1-undefined"}]},
        slots:[]
      }]
    };
    </script>
    """

    assert extract_bili_live_task_groups(html)[0]["task_ids"] == [
        "literal-!0-!1-undefined"
    ]


def test_nested_activity_group_keeps_shanghai_schedule() -> None:
    state = {
        "layerTree": [
            {
                "name": "EvaTabs",
                "props": {"activatedTabPanelId": "day-one"},
                "slots": [
                    {
                        "children": [
                            {
                                "name": "EvaTabs.Panel",
                                "props": {
                                    "id": "day-one",
                                    "tabItem": {
                                        "tabItemProps": {
                                            "textContent": {
                                                "content": "DAY1观赛奖励"
                                            }
                                        }
                                    },
                                },
                                "slots": [
                                    {
                                        "children": [
                                            {
                                                "name": "EvaText",
                                                "props": {
                                                    "content": (
                                                        "活动任务有效统计时间："
                                                        "2026年7月29日 17:30-"
                                                        "2026年7月30日 17:00"
                                                    )
                                                },
                                            },
                                            {
                                                "name": "EraTasklistPc",
                                                "props": {
                                                    "tasklist": [
                                                        {"taskId": "daily"}
                                                    ]
                                                },
                                            },
                                        ]
                                    }
                                ],
                            }
                        ]
                    }
                ],
            }
        ]
    }
    html = (
        "<script>window.__BILIACT_EVAPAGEDATA__ = "
        f"{json.dumps(state, ensure_ascii=False)}</script>"
    )

    group = extract_bili_live_task_groups(html)[0]

    assert group["start_at"] == "2026-07-29T17:30:00+08:00"
    assert group["end_at"] == "2026-07-30T17:00:00+08:00"


def test_active_day_collects_every_task_from_all_nested_task_lists() -> None:
    state = {
        "layerTree": [
            {
                "name": "EvaTabs",
                "props": {"activatedTabPanelId": "today"},
                "slots": [
                    {
                        "children": [
                            {
                                "name": "EvaTabs.Panel",
                                "props": {"id": "today"},
                                "slots": [
                                    {
                                        "children": [
                                            {
                                                "name": "EraTasklistPc",
                                                "props": {
                                                    "tasklist": [
                                                        {"taskId": "watch"},
                                                        {"taskId": "share"},
                                                    ]
                                                },
                                                "slots": [],
                                            },
                                            {
                                                "name": "EraTasklistPc",
                                                "props": {
                                                    "tasklist": [
                                                        {"taskId": "login"},
                                                        {"taskId": "watch"},
                                                    ]
                                                },
                                                "slots": [],
                                            },
                                        ]
                                    }
                                ],
                            }
                        ]
                    }
                ],
            }
        ]
    }
    html = (
        "<script>window.__BILIACT_EVAPAGEDATA__ = "
        f"{json.dumps(state)}</script>"
    )

    assert extract_bili_live_task_groups(html)[0]["task_ids"] == [
        "watch",
        "share",
        "login",
    ]


def test_current_nested_eva_activity_without_tabs() -> None:
    state = {
        "layerTree": [
            {
                "name": "EraTasklistPc",
                "props": {"tasklist": [{"taskId": "standalone-task"}]},
                "slots": [],
            }
        ]
    }
    html = (
        "<script>window.__BILIACT_EVAPAGEDATA__ = "
        f"{json.dumps(state)}</script>"
    )

    assert extract_bili_live_task_groups(html) == [
        {
            "label": "当前任务",
            "task_ids": ["standalone-task"],
            "active": True,
        }
    ]


def test_current_activity_repairs_bilibili_mojibake_label() -> None:
    state = {
        "layerTree": [
            {
                "name": "EvaTabs",
                "props": {"activatedTabPanelId": "today"},
                "slots": [
                    {
                        "children": [
                            {
                                "name": "EvaTabs.Panel",
                                "props": {
                                    "id": "today",
                                    "tabItem": {
                                        "tabItemProps": {
                                            "textContent": {
                                                "content": "DAY1밖힙쉽쟨"
                                            }
                                        }
                                    },
                                },
                                "slots": [
                                    {
                                        "children": [
                                            {
                                                "name": "EraTasklistPc",
                                                "props": {
                                                    "tasklist": [
                                                        {"taskId": "today-task"}
                                                    ]
                                                },
                                                "slots": [],
                                            }
                                        ]
                                    }
                                ],
                            }
                        ]
                    }
                ],
            }
        ]
    }
    html = (
        "<script>window.__BILIACT_EVAPAGEDATA__ = "
        f"{json.dumps(state, ensure_ascii=False)}</script>"
    )

    assert extract_bili_live_task_groups(html)[0]["label"] == "DAY1观赛奖励"
