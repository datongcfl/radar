"""Regression tests for three gaps found after PR #58 (block-aware extraction).

1. A page wrapped whole in one <form> (ASP.NET style) extracted nothing.
2. <br> inside a sentence split it, so the full sentence could not verify.
3. <aside> callouts and an article's own <header> inside <main>/<article>
   were dropped from the verification text.
"""
import unittest
from unittest import mock

from radar import draft
from radar.web import extract_html, verify_quotes

SENT = "酒店房态管理系统需要实时显示每间客房的入住、预抵、待打扫和维修状态。"
BODY = SENT * 6
CALLOUT = "注意：夜审之后房态会自动把所有在住房间滚动到下一个营业日，这一点必须提前告知前台。"
HEADING = "房态管理系统设计要点与实现方法说明文档"


class FormWrappedPage(unittest.TestCase):
    def test_whole_page_in_form_is_extracted(self):
        html = "<html><body><form id='form1'><div><p>%s</p></div></form></body></html>" % BODY
        page = extract_html(html)
        self.assertGreaterEqual(len(page["verify_text"]), 200)
        self.assertTrue(page["quotes"])
        self.assertEqual(verify_quotes([SENT], page["verify_text"]), "true")

    def test_nav_inside_form_wrapper_stays_out(self):
        html = ("<html><body><form id='form1'><nav><a>Home</a><a>Contact sales today</a></nav>"
                "<div><p>%s</p></div><footer>All rights reserved by nobody</footer></form></body></html>" % BODY)
        page = extract_html(html)
        self.assertNotIn("Contact sales", page["verify_text"])
        self.assertNotIn("All rights reserved", page["verify_text"])
        self.assertIn(SENT, page["verify_text"])

    def test_small_form_beside_real_body_is_still_dropped(self):
        html = ("<html><body><main><p>%s</p></main>"
                "<form><label>订阅我们的邮件列表获取最新产品消息与优惠信息</label></form></body></html>" % BODY)
        page = extract_html(html)
        self.assertNotIn("订阅我们的邮件列表", page["verify_text"])

    def test_cookie_banner_form_does_not_come_back(self):
        html = ("<html><body><form class='cookie-banner'><p>%s</p></form>"
                "<p>短正文。</p></body></html>" % ("We use cookies to improve your experience on this site. " * 8))
        page = extract_html(html)
        self.assertNotIn("We use cookies", page["verify_text"])


class BrInsideSentence(unittest.TestCase):
    HTML = ("<html><body><main><p>酒店房态管理系统需要实时显示每间客房的入住状态，<br>"
            "同时还要标出预抵、待打扫和维修三种情况。</p><p>%s</p></main></body></html>" % BODY)
    FULL = "酒店房态管理系统需要实时显示每间客房的入住状态，同时还要标出预抵、待打扫和维修三种情况。"

    def test_full_sentence_across_br_verifies(self):
        page = extract_html(self.HTML)
        self.assertEqual(verify_quotes([self.FULL], page["verify_text"]), "true")

    def test_english_words_across_br_do_not_glue(self):
        html = "<html><body><main><p>first line of the address<br>second line of it</p><p>%s</p></main></body></html>" % BODY
        page = extract_html(html)
        self.assertIn("address second", page["verify_text"])

    def test_splice_across_paragraphs_still_fails(self):
        html = ("<html><body><main><p>第一段讲的是房态页面必须在一屏之内显示全部楼层的客房。</p>"
                "<p>第二段讲的是夜审流程需要在凌晨两点之前由值班经理确认完成。</p><p>%s</p></main></body></html>" % (BODY * 2))
        page = extract_html(html)
        spliced = "第一段讲的是房态页面必须在一屏之内显示全部楼层的客房。第二段讲的是夜审流程需要在凌晨两点之前由值班经理确认完成。"
        self.assertNotEqual(verify_quotes([spliced], page["verify_text"]), "true")
        self.assertEqual(verify_quotes([spliced], page["verify_text"]), "false")


class AsideAndHeaderInsideMain(unittest.TestCase):
    def test_aside_callout_in_main_verifies_but_is_not_auto_quoted(self):
        html = "<html><body><main><p>%s</p><aside><p>%s</p></aside></main></body></html>" % (BODY, CALLOUT)
        page = extract_html(html)
        self.assertEqual(verify_quotes([CALLOUT], page["verify_text"]), "true")
        self.assertNotIn(CALLOUT, page["quotes"])
        self.assertNotIn(CALLOUT, page["text"])

    def test_article_header_title_verifies(self):
        html = "<html><body><article><header><h1>%s</h1></header><p>%s</p></article></body></html>" % (HEADING, BODY)
        page = extract_html(html)
        self.assertEqual(verify_quotes([HEADING], page["verify_text"]), "true")

    def test_site_header_and_sidebar_outside_main_stay_out(self):
        html = ("<html><body><header><p>站点顶栏：产品 价格 客户案例 关于我们 联系销售团队</p></header>"
                "<main><p>%s</p></main>"
                "<aside><p>侧栏推荐阅读：十篇你可能也感兴趣的酒店管理文章合集</p></aside></body></html>" % BODY)
        page = extract_html(html)
        self.assertNotIn("站点顶栏", page["verify_text"])
        self.assertNotIn("侧栏推荐阅读", page["verify_text"])

    def test_cookie_aside_inside_main_stays_out(self):
        html = ("<html><body><main><p>%s</p><aside class='cookie-consent'><p>我们使用 Cookie 来改善您的浏览体验，请选择接受。</p></aside>"
                "</main></body></html>" % BODY)
        page = extract_html(html)
        self.assertNotIn("我们使用 Cookie", page["verify_text"])

    def test_nav_inside_article_header_stays_out(self):
        html = ("<html><body><article><header><h1>%s</h1><nav><a>上一篇文章的标题链接</a><a>下一篇文章的标题链接</a></nav></header>"
                "<p>%s</p></article></body></html>" % (HEADING, BODY))
        page = extract_html(html)
        self.assertNotIn("上一篇文章", page["verify_text"])


def _draft(html):
    with mock.patch("radar.draft.fetch_text", return_value=(html, 200, None)):
        info, err = draft._fetch_web_draft("https://example.com/doc")
    return info


class ReviewRound2(unittest.TestCase):
    """Counter-examples from the PR #59 review."""

    FORM_PITCH = ("Subscribe to receive our BOQ templates, cable schedules and tender pricing sheets "
                  "for low-voltage projects every single week by email. Our sales engineers "
                  "will send you a sample BOQ with unit prices and labour rates as soon as you sign up.")

    def test_signup_form_beside_short_body_gives_no_quote_or_text(self):
        html = ("<html><body><p>Specifications.</p><form><label>%s</label>"
                "<input name='email'></form></body></html>" % self.FORM_PITCH)
        page = extract_html(html)
        self.assertNotIn("BOQ", page["verify_text"])
        self.assertNotIn("BOQ", page["text"])
        self.assertFalse(any("BOQ" in q for q in page["quotes"]))
        info = _draft(html)
        self.assertNotIn("BOQ", info["text"])
        self.assertFalse(any("BOQ" in q for q in info["quotes"]))
        self.assertEqual(info["evidence_level"], "metadata")
        from radar.model import load_pack
        from pathlib import Path
        pack = load_pack(Path(__file__).resolve().parents[1] / "packs" / "weak-current" / "pack.json")
        with mock.patch("radar.draft.fetch_text", return_value=(html, 200, None)):
            src, err = draft.draft_source("https://example.com/doc", pack, "SRC-900")
        self.assertFalse(any("BOQ" in q for q in (src or {}).get("quotes", [])))
        self.assertEqual((src or {}).get("covers", []), [])

    def test_short_document_wrapped_whole_in_form_is_read(self):
        sent = "Each rack must have two metered power strips on separate circuits."
        html = "<html><body><form id='aspnetForm'><div><h1>Rack power</h1><p>%s</p></div></form></body></html>" % sent
        page = extract_html(html)
        self.assertLess(len(page["verify_text"]), 200)
        self.assertIn(sent, page["quotes"])
        self.assertEqual(verify_quotes([sent], page["verify_text"]), "true")
        self.assertIn(sent, _draft(html)["quotes"])

    def test_header_and_aside_cannot_be_spliced(self):
        html = ("<html><body><article><header>Outlet metering</header><aside> is standard.</aside>"
                "<p>%s</p></article></body></html>" % (BODY * 2))
        page = extract_html(html)
        self.assertEqual(verify_quotes(["Outlet metering is standard."], page["verify_text"]), "false")
        self.assertEqual(verify_quotes(["Outlet metering"], page["verify_text"]), "true")
        self.assertEqual(verify_quotes(["is standard."], page["verify_text"]), "true")

    def test_adjacent_regions_without_body_do_not_splice_either(self):
        html = "<html><body><main><header>Outlet metering</header><aside> is standard.</aside></main></body></html>"
        page = extract_html(html)
        self.assertNotEqual(verify_quotes(["Outlet metering is standard."], page["verify_text"]), "true")

    def _draft_source(self, html):
        from pathlib import Path
        from radar.model import load_pack
        pack = load_pack(Path(__file__).resolve().parents[1] / "packs" / "weak-current" / "pack.json")
        with mock.patch("radar.draft.fetch_text", return_value=(html, 200, None)):
            src, err = draft.draft_source("https://example.com/doc", pack, "SRC-900")
        return src or {}

    SUBSCRIBE = "<form action='/subscribe'><h2>Newsletter</h2><p>%s</p><input type='email' name='e'><button>Subscribe</button></form>"
    SEARCH = "<form action='/search'><label>Search the site</label><input type='search' name='q'><button>Go</button></form>"

    def _assert_no_evidence(self, html):
        page = extract_html(html)
        self.assertEqual(page["quotes"], [])
        self.assertNotIn("BOQ", page["verify_text"])
        src = self._draft_source(html)
        self.assertEqual(src.get("quotes", []), [])
        self.assertEqual(src.get("covers", []), [])
        self.assertEqual(src.get("evidence_level"), "metadata")

    def test_subscribe_only_page_yields_no_evidence(self):
        self._assert_no_evidence("<html><body>%s</body></html>" % (self.SUBSCRIBE % self.FORM_PITCH))

    def test_search_plus_subscribe_page_yields_no_evidence(self):
        self._assert_no_evidence("<html><body>%s%s</body></html>" % (self.SEARCH, self.SUBSCRIBE % self.FORM_PITCH))

    def test_subscribe_form_with_only_a_label_and_input_yields_no_evidence(self):
        self._assert_no_evidence("<html><body><form><label>%s</label><input name='email'></form></body></html>" % self.FORM_PITCH)

    def test_wrapper_form_with_short_document_drafts_and_verifies(self):
        sent = "Each rack must have two metered power strips on separate circuits."
        html = ("<html><body><form id='aspnetForm'><input type='hidden' name='__VIEWSTATE' value='x'>"
                "<div><h1>Rack power</h1><p>%s</p></div></form></body></html>" % sent)
        page = extract_html(html)
        self.assertIn(sent, page["quotes"])
        self.assertEqual(verify_quotes([sent], page["verify_text"]), "true")
        self.assertIn(sent, self._draft_source(html).get("quotes", []))

    def test_wrapper_form_with_site_search_in_header_is_still_read(self):
        sent = "Each rack must have two metered power strips on separate circuits."
        html = ("<html><body><form id='form1'><header><input type='text' name='q'><button>Search</button></header>"
                "<div><p>%s</p></div></form></body></html>" % sent)
        page = extract_html(html)
        self.assertEqual(verify_quotes([sent], page["verify_text"]), "true")

    def test_wrapper_does_not_open_a_nested_or_sibling_real_form(self):
        sent = "Each rack must have two metered power strips on separate circuits."
        html = ("<html><body><form id='form1'><div><p>%s</p></div></form>%s</body></html>"
                % (sent, self.SUBSCRIBE % self.FORM_PITCH))
        page = extract_html(html)
        self.assertEqual(verify_quotes([sent], page["verify_text"]), "true")
        self.assertNotIn("BOQ", page["verify_text"])

    DOC_SENT = "Each rack must have two metered power strips on separate circuits."

    def test_submit_button_in_form_footer_keeps_subscribe_page_empty(self):
        self._assert_no_evidence(
            "<html><body><form action='/subscribe'><h2>Newsletter</h2><p>%s</p>"
            "<footer><button type='submit'>Subscribe</button></footer></form></body></html>" % self.FORM_PITCH)

    def test_field_and_submit_in_form_footer_keep_subscribe_page_empty(self):
        self._assert_no_evidence(
            "<html><body><form><p>%s</p><footer><input type='email' name='email'>"
            "<input type='submit' value='Join'></footer></form></body></html>" % self.FORM_PITCH)

    def test_unclosed_footer_with_submit_still_counts(self):
        self._assert_no_evidence(
            "<html><body><form><p>%s</p><footer><button>Subscribe</button></body></html>" % self.FORM_PITCH)

    def test_site_search_in_document_header_still_allows_reading(self):
        for field in ("<input type='search' name='term'>", "<input type='text' name='q'>",
                      "<input type='text' placeholder='搜索文档'>"):
            with self.subTest(field=field):
                html = ("<html><body><form id='form1'><header>%s<button type='submit'>Go</button></header>"
                        "<div><p>%s</p></div></form></body></html>" % (field, self.DOC_SENT))
                page = extract_html(html)
                self.assertEqual(verify_quotes([self.DOC_SENT], page["verify_text"]), "true")
                self.assertIn(self.DOC_SENT, page["quotes"])

    def test_typed_print_button_in_document_does_not_block_reading(self):
        html = ("<html><body><form id='form1'><div><p>%s</p><button type='button' onclick='print()'>Print</button>"
                "<input type='button' value='Top'></div></form></body></html>" % self.DOC_SENT)
        page = extract_html(html)
        self.assertEqual(verify_quotes([self.DOC_SENT], page["verify_text"]), "true")

    def test_untyped_button_in_document_blocks_reading_known_limit(self):
        # HTML default for <button> is submit, so the form is treated as a real form.
        html = ("<html><body><form id='form1'><div><p>%s</p><button>Print</button></div></form></body></html>"
                % self.DOC_SENT)
        self.assertEqual(extract_html(html)["quotes"], [])

    def test_submit_button_outside_form_tied_by_form_attribute(self):
        self._assert_no_evidence(
            "<html><body><form id='sub'><p>%s</p></form>"
            "<button type='submit' form='sub'>Subscribe</button></body></html>" % self.FORM_PITCH)

    def test_label_alone_marks_a_real_form(self):
        self._assert_no_evidence(
            "<html><body><form><label for='e'>%s</label></form></body></html>" % self.FORM_PITCH)

    def _subscribe_footer(self, controls):
        return ("<html><body><form action='/subscribe'><h2>Newsletter</h2><p>%s</p><footer>%s</footer></form>"
                "</body></html>" % (self.FORM_PITCH, controls))

    def test_email_field_labelled_research_newsletter_is_not_a_search_box(self):
        self._assert_no_evidence(self._subscribe_footer(
            "<input type='email' aria-label='Email for research newsletter'><button type='submit'>Subscribe</button>"))

    def test_text_field_labelled_research_is_not_a_search_box(self):
        self._assert_no_evidence(self._subscribe_footer(
            "<input type='text' name='research_email' placeholder='Your research email'><button>Subscribe</button>"))

    def test_explicit_email_type_wins_over_search_like_name(self):
        self._assert_no_evidence(self._subscribe_footer(
            "<input type='email' name='q' placeholder='search updates by email'><button>Subscribe</button>"))

    def test_search_box_beside_email_field_does_not_excuse_the_subscription(self):
        self._assert_no_evidence(self._subscribe_footer(
            "<input type='search' name='q'><input type='email' name='email'><button type='submit'>Subscribe</button>"))

    def test_search_box_beside_select_or_textarea_does_not_excuse_the_form(self):
        for field in ("<select name='plan'><option>Pro</option></select>", "<textarea name='msg'></textarea>",
                      "<input type='checkbox' name='agree'>"):
            with self.subTest(field=field):
                self._assert_no_evidence(self._subscribe_footer(
                    "<input type='search' name='q'>%s<button>Send</button>" % field))

    def test_search_box_in_form_body_outside_any_region_still_counts(self):
        self._assert_no_evidence(
            "<html><body><form><p>%s</p><input type='search' name='q'><button>Go</button></form></body></html>"
            % self.FORM_PITCH)

    def test_field_in_nested_region_is_not_hidden_by_outer_search_box(self):
        for inner in ("<nav><input type='email' name='email'><button type='submit'>Subscribe</button></nav>",
                      "<aside><input type='email' name='email'></aside>",
                      "<nav><aside><div><select name='plan'><option>Pro</option></select></div></aside></nav>"):
            for outer in ("header", "footer"):
                with self.subTest(inner=inner, outer=outer):
                    self._assert_no_evidence(
                        "<html><body><form action='/subscribe'><h2>Newsletter</h2><p>%s</p>"
                        "<%s><input type='search' name='q'>%s</%s></form></body></html>"
                        % (self.FORM_PITCH, outer, inner, outer))

    def test_unclosed_nav_in_search_header_does_not_swallow_the_form_button(self):
        self._assert_no_evidence(
            "<html><body><form action='/subscribe'>"
            "<header><input type='search' name='q'><nav><a href='/'>Home</a></header>"
            "<p>%s</p><button type='submit'>Subscribe</button></form></body></html>" % self.FORM_PITCH)

    def test_stray_end_tag_in_search_header_does_not_block_the_document(self):
        html = ("<html><body><form id='form1'><header><input type='search' name='q'></nav>"
                "<button type='submit'>Go</button></header><div><p>%s</p></div></form></body></html>"
                % self.DOC_SENT)
        page = extract_html(html)
        self.assertEqual(verify_quotes([self.DOC_SENT], page["verify_text"]), "true")
        self.assertIn(self.DOC_SENT, page["quotes"])

    def test_region_end_tag_does_not_close_a_form(self):
        self._assert_no_evidence(
            "<html><body><header><form action='/subscribe'><p>%s</p></header>"
            "<input type='email' name='email'><button>Subscribe</button></form></body></html>" % self.FORM_PITCH)

    def test_search_form_inside_a_region_around_it_is_still_a_real_form(self):
        for shell in ("<main><aside>%s</aside></main>", "<article><header>%s</header></article>",
                      "<aside>%s</aside>", "<main><aside><div>%s</div></aside></main>"):
            with self.subTest(shell=shell):
                form = ("<form action='/search'><p>%s</p><input type='search' name='q'></form>" % self.FORM_PITCH)
                html = "<html><body>%s</body></html>" % (shell % form)
                page = extract_html(html)
                self.assertNotIn("BOQ", page["verify_text"])
                self._assert_no_evidence(html)

    def test_nested_search_region_inside_plain_region_is_still_a_search_widget(self):
        html = ("<html><body><form id='form1'><header><a href='/'>Home</a><nav><input type='search' name='q'>"
                "<button type='submit'>Go</button></nav></header><div><p>%s</p></div></form></body></html>"
                % self.DOC_SENT)
        self.assertEqual(verify_quotes([self.DOC_SENT], extract_html(html)["verify_text"]), "true")

    def test_inline_callout_between_bare_text_does_not_splice_a_quote(self):
        filler = "Each rack must have two metered power strips on separate circuits. " * 6
        for tag in ("aside", "header"):
            with self.subTest(tag=tag):
                html = ("<html><body><main><p>%s</p><div>Outlet metering <%s><p>Callout note about audits.</p></%s>"
                        " is standard across all racks in the hall.</div></main></body></html>" % (filler, tag, tag))
                page = extract_html(html)
                spliced = "Outlet metering is standard across all racks in the hall."
                self.assertNotIn(spliced, page["text"])
                self.assertNotIn(spliced, page["quote_text"])
                self.assertEqual(verify_quotes([spliced], page["verify_text"]), "false")
                for q in page["quotes"]:
                    self.assertEqual(verify_quotes([q], page["verify_text"]), "true", q)

    def test_skipped_block_between_bare_text_does_not_splice_verify_text(self):
        for block in ("<nav><a href='/'>Home</a></nav>", "<form><input name='email'></form>",
                      "<footer>Copyright</footer>"):
            with self.subTest(block=block):
                filler = "<p>%s</p>" % ("Each rack must have two metered power strips on separate circuits. " * 6)
                html = ("<html><body>%s<div>Outlet metering %s is standard across all racks.</div></body></html>"
                        % (filler, block))
                page = extract_html(html)
                self.assertEqual(
                    verify_quotes(["Outlet metering is standard across all racks."], page["verify_text"]), "false")

    def test_callout_only_page_gets_no_meta_description_quote(self):
        html = ("<html><head><meta name='description' content='A long enough page description for the fallback.'>"
                "</head><body><main><aside><p>Only a callout note lives on this page, nothing else.</p></aside>"
                "</main></body></html>")
        self.assertEqual(extract_html(html)["quotes"], [])

    def _callout_cases(self):
        short_main = "<p>客房状态分为在住、预抵、待打扫、空净和维修五种，前台每班都要核对。</p>"
        long_main = "<p>%s</p>" % BODY
        aside = "<aside><p>%s</p></aside>" % CALLOUT
        return {
            "long main": "<html><body><main>%s%s</main></body></html>" % (long_main, aside),
            "short main": "<html><body><main>%s%s</main></body></html>" % (short_main, aside),
            "whole page in form": "<html><body><form id='f'><article>%s%s</article></form></body></html>" % (long_main * 2, aside),
            "short article in form": "<html><body><form id='f'><article>%s%s</article></form></body></html>" % (short_main, aside),
        }

    def test_callout_verifies_and_is_never_auto_quoted_in_every_layout(self):
        for name, html in self._callout_cases().items():
            with self.subTest(layout=name):
                page = extract_html(html)
                self.assertEqual(verify_quotes([CALLOUT], page["verify_text"]), "true")
                self.assertNotIn(CALLOUT, page["quotes"])
                self.assertNotIn(CALLOUT, page["text"])
                info = _draft(html)
                self.assertNotIn(CALLOUT, info["quotes"])
                self.assertTrue(info["quotes"])

    def test_callout_only_page_has_no_auto_quote(self):
        html = "<html><body><main><aside><p>%s</p></aside></main></body></html>" % CALLOUT
        page = extract_html(html)
        self.assertEqual(page["quotes"], [])
        self.assertEqual(_draft(html)["quotes"], [])

    def test_br_inside_one_paragraph_still_verifies(self):
        page = extract_html(BrInsideSentence.HTML)
        self.assertEqual(verify_quotes([BrInsideSentence.FULL], page["verify_text"]), "true")


if __name__ == "__main__":
    unittest.main()
