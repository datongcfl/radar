"""Regression tests for three gaps found after PR #58 (block-aware extraction).

1. A page wrapped whole in one <form> (ASP.NET style) extracted nothing.
2. <br> inside a sentence split it, so the full sentence could not verify.
3. <aside> callouts and an article's own <header> inside <main>/<article>
   were dropped from the verification text.
"""
import unittest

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


if __name__ == "__main__":
    unittest.main()
