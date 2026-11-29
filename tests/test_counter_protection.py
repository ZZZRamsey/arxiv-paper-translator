import unittest
import tempfile
from pathlib import Path
from paper_translate.translate import (bilingual_title, title_content,
                                       validate_structure, Translator, restore)
from paper_translate.cli import repair_model_tex, xetex_compatible
from paper_translate.translate import OPAQUE, mask
from paper_translate.fonts import FONT_FILE, ensure_cjk_font
from paper_translate.zotero import ZoteroLocal

class CounterProtectionTests(unittest.TestCase):
    def test_unbraced_command_definition_is_opaque(self):
        source = r'\renewcommand\thesubsection{\Alph{section}.\arabic{subsection}}'
        self.assertIsNotNone(OPAQUE.fullmatch(source))
        masked, saved = mask(source)
        self.assertNotIn('section', masked)
        self.assertEqual(saved, [source])

    def test_generic_command_optional_arguments_are_opaque(self):
        source = r'\makebox[\linewidth][c]{Caption}'
        masked, saved = mask(source)
        self.assertEqual(masked, '[[[T0]]][[[T1]]]Caption[[[T2]]]')
        self.assertEqual(saved, [r'\makebox[\linewidth][c]', '{', '}'])

    def test_page_style_identifiers_are_opaque(self):
        source = r'\thispagestyle{empty}\pagestyle{headings}\pagenumbering{roman}'
        masked, saved = mask(source)
        self.assertEqual(masked, '[[[T0]]][[[T1]]][[[T2]]]')
        self.assertEqual(saved, [
            r'\thispagestyle{empty}',
            r'\pagestyle{headings}',
            r'\pagenumbering{roman}',
        ])

    def test_subcaptionbox_post_caption_options_are_opaque(self):
        source = r'\subcaptionbox{Attention \label{fig:x}}[0.58\linewidth]{Content}'
        masked, saved = mask(source)
        self.assertIn('[[[T4]]]', masked)
        self.assertIn('Attention', masked)
        self.assertIn('[0.58\\linewidth]', saved)

    def test_identifier_only_blocks_do_not_require_han_text(self):
        source = r'\paragraph{TX-G2.}'
        masked, saved = mask(source)
        self.assertEqual(restore(masked, saved, masked), source)

    def test_mixed_case_model_identifiers_do_not_require_han_text(self):
        source = r'\section{MolmoAct}\label{sec:model}'
        masked, saved = mask(source)
        self.assertEqual(restore(masked, saved, masked), source)

    def test_restore_removes_zero_width_marks_from_model_output(self):
        self.assertEqual(restore('中文\u200b文本', [], 'English text'), '中文文本')

    def test_restore_removes_control_characters_from_model_output(self):
        self.assertEqual(restore('中文\x10公式\x11文本', [], 'English text'), '中文 公式 文本')

    def test_reference_alias_arguments_are_opaque(self):
        masked, saved = mask(r'As shown in \fig{8_main_results} and \eqn{loss}.')
        self.assertEqual(masked, 'As shown in [[[T0]]] and [[[T1]]].')
        self.assertEqual(saved, [r'\fig{8_main_results}', r'\eqn{loss}'])

    def test_multiline_graphic_options_and_paths_are_opaque(self):
        source = r'''\includegraphics[
    width=0.32\textwidth
]{asset/point/point1.pdf}'''
        masked, saved = mask(source)
        self.assertEqual(masked, '[[[T0]]]')
        self.assertEqual(saved, [source])

    def test_restore_cached_counter_names_without_changing_prose(self):
        original = r'\Alph{section}.\arabic{subsection}\section{APPENDIX}'
        translated = r'\Alph{章节}.\arabic{子章节}\section{附录}'
        self.assertEqual(repair_model_tex(translated, original),
                         r'\Alph{section}.\arabic{subsection}\section{附录}')

        original = r'\refstepcounter{table}\setcounter{table}{2}'
        translated = r'\refstepcounter{表}\setcounter{表}{2}'
        self.assertEqual(repair_model_tex(translated, original), original)

    def test_refstepcounter_keeps_counter_identifier_opaque(self):
        source = r'\refstepcounter{table}\textbf{Table \thetable.}'
        masked, saved = mask(source)
        self.assertEqual(masked, '[[[T0]]][[[T1]]][[[T2]]]Table [[[T3]]].[[[T4]]]')
        self.assertEqual(saved, [r'\refstepcounter{table}', r'\textbf', '{', r'\thetable', '}'])

    def test_structure_rejects_corrupted_or_missing_macros(self):
        original = r'\renewcommand\thesection{\Alph{section}}'
        for corrupt in (r'\renewcommand\thesection{\Alph{章节}}', ''):
            with self.assertRaises(ValueError):
                validate_structure(original, corrupt)
        validate_structure(original + r'\section{Appendix}', original + r'\section{附录}')

    def test_structure_rejects_environment_and_reference_changes(self):
        original = r'\begin{figure}\label{fig:overview}\end{figure} See~\ref{fig:overview}.'
        with self.assertRaises(ValueError):
            validate_structure(original, r'\begin{table}\label{fig:overview}\end{table} See~\ref{fig:overview}.')
        with self.assertRaises(ValueError):
            validate_structure(original, r'\begin{figure}\label{fig:changed}\end{figure} See~\ref{fig:changed}.')

    def test_multiline_titles_and_nested_options_are_protected(self):
        source = '\\title[\nShort title\n]{Long title}\n\\begin{document}'
        self.assertEqual(title_content(source), (22, 32))
        masked, saved = mask(r'\subfloat[Caption [detail]]{asset/a.pdf}')
        self.assertEqual(masked, '[[[T0]]]')
        self.assertEqual(saved, [r'\subfloat[Caption [detail]]{asset/a.pdf}'])

    def test_definition_and_resource_commands_are_opaque(self):
        for source in (
            r'\newenvironment{foo}[1]{\textbf{#1}}{\endgroup}',
            r'\def\foo#1{#1 + English}',
            r'\DeclareMathOperator{\argmax}{arg\,max}',
            r'\lstinputlisting[language=Python]{src/example.py}',
            r'\inputminted[fontsize=\small]{python}{src/example.py}',
            r'\verb|a_b|',
            r'\mintinline{python}|a_b|',
        ):
            masked, saved = mask(source)
            self.assertEqual(masked, '[[[T0]]]', source)
            self.assertEqual(saved, [source], source)

    def test_layout_options_leave_visible_text_translatable(self):
        masked, saved = mask(r'\raisebox{-.5\height}[0pt][0pt]{English text}')
        self.assertEqual(masked, '[[[T0]]][[[T1]]]English text[[[T2]]]')
        self.assertEqual(saved, [r'\raisebox{-.5\height}[0pt][0pt]', '{', '}'])

    def test_bad_local_cache_is_not_reused(self):
        with tempfile.TemporaryDirectory() as directory:
            model = Translator('', 'test', Path(directory), max_requests=0, local='http://localhost:11434')
            source = r'Section \Alph{section} describes the method.'
            model.cache_path(source).write_text(r'第 \Alph{章节} 节介绍方法。')
            with self.assertRaises(RuntimeError):
                model.translate_local(source)
            self.assertEqual(model.hits, 0)

    def test_local_cache_allows_number_words_to_become_digits(self):
        with tempfile.TemporaryDirectory() as directory:
            model = Translator('', 'test', Path(directory), max_requests=0, local='http://localhost:11434')
            source = 'The run takes three minutes.'
            model.cache_path(source).write_text('运行需要 3 分钟。')
            self.assertEqual(model.translate_local(source), '运行需要 3 分钟。')
            self.assertEqual(model.hits, 1)

    def test_zotero_does_not_match_empty_note_title(self):
        from paper_translate.zotero import ZoteroLocal
        self.assertFalse(ZoteroLocal._matches({'data': {'itemType': 'note'}}, '2504.14904', ''))
        self.assertFalse(ZoteroLocal._matches({'data': {'itemType': 'note', 'title': '2504.14904'}}, '2504.14904', ''))
        self.assertTrue(ZoteroLocal._matches({'data': {'itemType': 'preprint', 'url': 'https://arxiv.org/abs/2504.14904'}}, '2504.14904', ''))

    def test_zotero_arxiv_match_is_exact(self):
        self.assertTrue(ZoteroLocal._matches({'data': {'itemType': 'preprint', 'extra': 'arXiv:2605.27365v2'}}, '2605.27365', ''))
        self.assertFalse(ZoteroLocal._matches({'data': {'itemType': 'preprint', 'extra': 'arXiv:12605.27365'}}, '2605.27365', ''))
        self.assertFalse(ZoteroLocal._matches({'data': {'itemType': 'preprint', 'title': '2605.27365'}}, '2605.27365', ''))

    def test_missing_font_reports_and_uses_downloaded_fallback(self):
        messages = []
        self.assertEqual(ensure_cjk_font('Definitely Missing Font', messages.append), str(FONT_FILE))
        self.assertTrue(any('未找到' in message for message in messages))

    def test_unicode_compilation_uses_path_font_and_disables_microtype_tracking(self):
        from paper_translate.cli import configure_chinese
        result = configure_chinese("\\documentclass{article}\n\\begin{document}测试\\end{document}", 'Songti SC')
        self.assertIn('Extension=.ttc,FontIndex=0', result)
        self.assertIn('\\microtypesetup{protrusion=false,expansion=false,tracking=false}', result)
        self.assertIn('\\ifdefined\\microtypesetup', result)
        self.assertIn('\\renewcommand{\\ul}[1]{\\underline{#1}}', result)

    def test_bilingual_title_drops_a_dangling_translated_linebreak(self):
        original = '\\title{Original \\\\for Embodied Intelligence}\n\\begin{document}'
        translated = '\\title{具身智能规划 \\\\}\n\\begin{document}'
        result = bilingual_title(original, translated)
        self.assertIn(r'{\large 具身智能规划}\par', result)

    def test_bilingual_icml_title_uses_linebreak_inside_twocolumn_argument(self):
        original = '\\begin{document}\n\\icmltitle{Original Title}'
        translated = '\\begin{document}\n\\icmltitle{中文标题}'
        result = bilingual_title(original, translated)
        self.assertIn(r'\\ Original Title', result)
        self.assertNotIn(r'\par\vspace', result)

    def test_layout_arguments_restore_tex_punctuation(self):
        original = r"\resizebox{1.0\linewidth}{!}{English prose}"
        translated = r"\resizebox{1.0\linewidth}{！}{中文译文}"
        self.assertEqual(
            repair_model_tex(translated, original),
            r"\resizebox{1.0\linewidth}{!}{中文译文}",
        )

    def test_xetex_skips_legacy_pdftex_font_maps(self):
        source = (
            r"\pdfmapline{+NVIDIASans_Rg < NVIDIA-Sans-Font-TTF/NVIDIASans_Rg.ttf <T1-WGL4.enc}"
            "\n\\renewcommand{\\rmdefault}{NVIDIASans}\n"
        )
        patched = xetex_compatible(source)
        self.assertNotIn(r"\pdfmapline", patched)
        self.assertIn(r"\renewcommand{\rmdefault}{lmr}", patched)
