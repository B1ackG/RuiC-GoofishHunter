"""IM WebSocket 帧解析：会话列表拿数字 ID、消息方向与 base64 文本兜底。"""
import base64
import json

from hunter.goofish.session import _parse_im_conversations, _parse_im_messages


def _conv(*, item_id="1001", seller_id="9001", me="1111", summary="在吗",
          sender="9001", red=0, ts=1796960890273, mid="m1"):
    return {
        "singleChatUserConversation": {
            "redPoint": red,
            "modifyTime": ts,
            "singleChatConversation": {
                "cid": "123@goofish",
                "pairFirst": f"{seller_id}@goofish",
                "pairSecond": f"{me}@goofish",
                "extension": {
                    "itemId": item_id,
                    "itemSellerId": seller_id,
                    "extUserId": me,
                    "itemTitle": "16寸便携屏",
                },
            },
            "lastMessage": {
                "message": {
                    "messageId": mid,
                    "createAt": ts,
                    "sender": {"uid": f"{sender}@goofish"},
                    "extension": {"reminderTitle": "小明"},
                    "content": {"custom": {"summary": summary}},
                }
            },
        }
    }


def test_parse_conversations_keeps_numeric_ids_and_peer():
    payload = {"body": {"userConvs": [_conv(), _conv(item_id="", seller_id="")]}}
    convs = _parse_im_conversations(payload)
    # 系统通知那种没有 itemId 的会话会被丢掉
    assert len(convs) == 1
    conv = convs[0]
    assert conv["item_id"] == "1001"
    assert conv["seller_id"] == "9001"
    assert conv["last_sender"] == "9001"
    assert conv["last_message"] == "在吗"
    assert conv["last_message_id"] == "m1"
    assert conv["nick"] == "小明"


def test_parse_conversations_peer_falls_back_to_pair_first():
    entry = _conv()
    ext = entry["singleChatUserConversation"]["singleChatConversation"]["extension"]
    ext.pop("itemSellerId")
    convs = _parse_im_conversations({"body": {"userConvs": [entry]}})
    assert convs[0]["seller_id"] == "9001"


def test_parse_conversations_when_i_am_the_seller():
    """别人来问我自己挂的宝贝：itemSellerId 是我，对方应该是买家。"""
    entry = _conv(seller_id="2222", me="1111")
    ext = entry["singleChatUserConversation"]["singleChatConversation"]["extension"]
    ext["itemSellerId"] = "1111"
    convs = _parse_im_conversations({"body": {"userConvs": [entry]}})
    assert convs[0]["seller_id"] == "2222"


def test_parse_conversations_ignores_nick_of_my_own_message():
    convs = _parse_im_conversations({"body": {"userConvs": [_conv(sender="1111")]}})
    assert convs[0]["last_sender"] == "1111"
    assert convs[0]["nick"] == ""  # 最后一条是我发的，不能把昵称当卖家昵称


def test_parse_messages_direction_and_base64_fallback():
    data = base64.b64encode(
        json.dumps({"contentType": 1, "text": {"text": "图片里的价格"}}).encode("utf-8")
    ).decode("utf-8")
    payload = {
        "body": {
            "userMessageModels": [
                {"message": {"messageId": "a", "createAt": 2, "sender": {"uid": "9001@goofish"},
                             "content": {"custom": {"summary": "最低 1800"}}}},
                {"message": {"messageId": "b", "createAt": 1, "sender": {"uid": "1111@goofish"},
                             "content": {"custom": {"data": data}}}},
            ]
        }
    }
    messages = _parse_im_messages(payload, "9001")
    assert [m["direction"] for m in messages] == ["me", "seller"]
    assert messages[1]["text"] == "最低 1800"
    assert messages[0]["text"] == "图片里的价格"


def test_parse_messages_skips_empty_text():
    payload = {"body": {"userMessageModels": [
        {"message": {"messageId": "x", "createAt": 1, "sender": {"uid": "9001@goofish"},
                     "content": {"custom": {"summary": ""}}}},
    ]}}
    assert _parse_im_messages(payload, "9001") == []
