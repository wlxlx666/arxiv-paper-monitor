# main.py - 适配GitHub Actions的版本
import sys
import os
import json
import logging
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime

# Windows 控制台默认 GBK，会因 emoji 打印崩溃；统一改用 UTF-8 输出
if sys.stdout and hasattr(sys.stdout, 'reconfigure'):
    try:
        sys.stdout.reconfigure(encoding='utf-8', errors='replace')
        sys.stderr.reconfigure(encoding='utf-8', errors='replace')
    except Exception:
        pass

from config import Config
from arxiv_fetcher import ArxivFetcher
from email_sender import EmailSender
from llm_summarizer import LLMSummarizer
from author_profiles import AuthorProfiles

# 配置日志
logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s - %(levelname)s - %(message)s',
    handlers=[
        logging.StreamHandler()
    ]
)
logger = logging.getLogger(__name__)

class ArxivDailyDigest:
    def __init__(self):
        self.fetcher = ArxivFetcher()
        self.email_sender = EmailSender()
        self.summarizer = LLMSummarizer()
        self.author_profiles = AuthorProfiles()

    def run(self, test_mode=False):
        """运行一次任务，返回是否成功（成功发送邮件为 True）"""
        logger.info("=" * 60)
        logger.info(f"开始执行Arxiv论文抓取任务 - {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}")
        logger.info(f"AI精读引擎: {'已启用(DeepSeek)' if self.summarizer.enabled else '未启用(将直接展示原始摘要)'}")

        success = False
        try:
            # 1. 获取论文
            # 按小时窗口抓取（默认当前时间前 28 小时）
            days_back = 0 if test_mode else None
            hours_back = None if test_mode else getattr(Config, 'FETCH_HOURS', 28)
            papers = self.fetcher.fetch_recent_papers(days_back=days_back, hours_back=hours_back)

            # 跨天去重：跳过已经成功推送过的论文（时间窗重叠/跨时区不会重复推送）
            if papers and not test_mode:
                seen = set(self._load_seen_ids())
                if seen:
                    fresh = [p for p in papers if p['id'] not in seen]
                    skipped = len(papers) - len(fresh)
                    if skipped:
                        logger.info(f"跳过 {skipped} 篇已推送过的论文（跨天去重）")
                    papers = fresh

            # 2. 生成摘要
            summaries = []
            if papers:
                papers, summaries = self._enrich_papers(papers)
                logger.info(f"找到 {len(papers)} 篇相关论文")
            else:
                logger.info("今日没有找到相关论文，将发送『无新论文』通知")

            # 3. 总是发送邮件（无论有无论文）
            success = self.email_sender.send_digest(papers, summaries)

            if success:
                if papers:
                    logger.info(f"✅ 任务完成！成功发送 {len(papers)} 篇论文摘要")
                    if not test_mode:
                        self._record_seen_ids([p['id'] for p in papers])
                else:
                    logger.info("✅ 任务完成！已发送『今日无新论文』通知")
            else:
                logger.error("邮件发送失败")

        except Exception as e:
            logger.exception(f"任务执行失败: {e}")

        logger.info("=" * 60)
        return success

    def _load_seen_ids(self) -> list:
        """读取已成功推送过的论文 ID 列表（按时间顺序）"""
        path = getattr(Config, 'SEEN_IDS_FILE', None)
        if not path:
            return []
        try:
            with open(path, 'r', encoding='utf-8') as f:
                data = json.load(f)
            ids = data.get('ids', []) if isinstance(data, dict) else data
            return [str(i) for i in ids]
        except FileNotFoundError:
            return []
        except Exception as e:
            logger.warning(f"读取已推送论文状态失败: {e}")
            return []

    def _record_seen_ids(self, new_ids: list):
        """把本次成功推送的论文 ID 追加到状态文件，只保留最近 SEEN_IDS_MAX 条"""
        path = getattr(Config, 'SEEN_IDS_FILE', None)
        if not path or not new_ids:
            return
        try:
            ids = self._load_seen_ids()
            known = set(ids)
            for i in new_ids:
                if i not in known:
                    ids.append(i)
                    known.add(i)
            max_keep = getattr(Config, 'SEEN_IDS_MAX', 2000)
            if len(ids) > max_keep:
                ids = ids[-max_keep:]
            abs_path = os.path.abspath(path)
            parent = os.path.dirname(abs_path)
            if parent:
                os.makedirs(parent, exist_ok=True)
            tmp_path = abs_path + '.tmp'
            with open(tmp_path, 'w', encoding='utf-8') as f:
                json.dump({'ids': ids}, f, ensure_ascii=False)
            os.replace(tmp_path, abs_path)
        except Exception as e:
            logger.warning(f"保存已推送论文状态失败: {e}")

    def _enrich_papers(self, papers: list):
        """AI 打分 → 并发精读全文/作者画像/图1 → 拼装每篇摘要"""
        # 第一步：AI 批量打分（读摘要），得到 importance 和 reason
        scores = self.summarizer.score_papers(papers)
        for i, paper in enumerate(papers):
            s = scores.get(i, {})
            paper['importance'] = s.get('importance', 3)
            paper['reason'] = s.get('reason', '')
            paper['ai_summary'] = None
            paper['highlights'] = []
            paper['is_top'] = False
            paper['full_text_read'] = False

        top_n = getattr(Config, 'PDF_READ_COUNT', 5)

        # 第二步：按 importance 选出精读名单
        deep_read_indexes = []
        if self.summarizer.enabled and scores:
            deep_read_indexes = self.summarizer.select_top_for_deep_read(scores, top_n)
            logger.info(f"AI 挑选 {len(deep_read_indexes)} 篇论文下载全文精读")

        # 需要处理的论文：精读名单 ∪ 预计进入 Top N 的论文（后者需要作者画像与图1）
        if scores:
            ranked = sorted(scores.items(), key=lambda kv: kv[1]["importance"], reverse=True)
            predicted_top = [idx for idx, _ in ranked[:top_n] if 0 <= idx < len(papers)]
        else:
            predicted_top = list(range(min(top_n, len(papers))))
        deep_set = {idx for idx in deep_read_indexes if 0 <= idx < len(papers)}
        need_top = set(predicted_top)
        work_indexes = sorted(deep_set | need_top)

        # 每篇论文：PDF 只下载一次，文本提取 / AI 总结 / 作者画像 / 图1提取 全部并发执行
        results = {}
        if work_indexes:
            outer_workers = min(len(work_indexes), 8)
            inner_workers = max(1, int(getattr(Config, 'MAX_WORKERS', 16)))
            with ThreadPoolExecutor(max_workers=outer_workers) as outer, \
                    ThreadPoolExecutor(max_workers=inner_workers) as inner:
                futures = {
                    outer.submit(
                        self._process_paper, papers[idx], idx in deep_set, idx in need_top, inner
                    ): idx
                    for idx in work_indexes
                }
                for fut in as_completed(futures):
                    idx = futures[fut]
                    try:
                        results[idx] = fut.result()
                    except Exception as e:
                        logger.warning(f"论文处理失败 [{papers[idx].get('title', '')[:40]}]: {e}")
                        results[idx] = {}

        # 回填精读结果
        for idx in deep_read_indexes:
            if idx >= len(papers):
                continue
            paper = papers[idx]
            res = results.get(idx) or {}
            full_text = res.get('full_text')
            if full_text:
                paper['full_text_read'] = True
                paper['full_text'] = full_text  # 供作者画像解析复用，避免重复下载 PDF
                result = res.get('summary')
                if result:
                    paper['ai_summary'] = result['summary']
                    paper['highlights'] = result['highlights']
                    paper['importance'] = max(paper['importance'], 4)
            else:
                logger.info(f"PDF 获取失败，降级为摘要总结: {paper['title'][:50]}")

        # 回填作者画像与图1（仅 Top N 论文展示）
        for idx in predicted_top:
            if idx >= len(papers):
                continue
            res = results.get(idx) or {}
            papers[idx]['author_profiles'] = res.get('author_profiles')
            papers[idx]['figure1'] = res.get('figure1')

        # 第三步：按 importance 排序，标记前 TOP_N 篇为今日最值得读
        papers.sort(key=lambda p: p.get('importance', 3), reverse=True)
        for paper in papers[:top_n]:
            paper['is_top'] = True
        for paper in papers:
            if not paper.get('is_top'):
                paper.pop('author_profiles', None)
                paper.pop('figure1', None)

        # 第四步：组装邮件展示文本
        summaries = [self._build_paper_summary(p) for p in papers]
        return papers, summaries

    def _process_paper(self, paper: dict, need_deep_read: bool, need_top: bool, pool) -> dict:
        """单篇论文流水线：PDF 下载并提取一次，随后并发执行 AI 总结、作者画像、图1提取"""
        res = {'full_text': None, 'summary': None, 'author_profiles': None, 'figure1': None}
        pdf_bytes = self.fetcher.download_pdf(paper)
        full_text = self.fetcher.extract_text(pdf_bytes) if pdf_bytes else None
        res['full_text'] = full_text

        leaf = {}
        if need_deep_read and self.summarizer.enabled:
            if full_text:
                leaf['summary'] = pool.submit(self.summarizer.summarize_paper, paper, full_text)
            else:
                logger.info(f"PDF 获取失败，降级为摘要总结: {paper['title'][:50]}")
        if need_top:
            leaf['author_profiles'] = pool.submit(
                self.author_profiles.build_author_profiles, paper, full_text
            )
            if getattr(Config, 'EXTRACT_FIGURE1', True):
                leaf['figure1'] = pool.submit(self.fetcher.extract_figure1, paper, pdf_bytes)

        for key, fut in leaf.items():
            try:
                res[key] = fut.result()
            except Exception as e:
                logger.warning(f"{key} 处理失败 [{paper.get('title', '')[:40]}]: {e}")
        return res

    def _build_paper_summary(self, paper: dict) -> str:
        """生成单篇论文在邮件中的展示文本"""
        lines = [
            "=" * 60,
            f"📄 标题: {paper['title']}",
            "",
            f"👥 作者: {', '.join(paper['authors'][:3])}{' 等' if len(paper['authors']) > 3 else ''}",
            f"📅 发布时间: {paper['published']}",
            f"📚 分类: {paper['primary_category']}",
            f"🏷️ 命中关键词: {', '.join(paper.get('matched_keywords', ['未知']))}",
        ]
        if paper.get('reason'):
            lines.append(f"💡 AI 相关度: {paper['reason']} (重要性 {paper.get('importance', '?')}/5)")
        lines.append("")
        if paper.get('ai_summary'):
            lines.append("🤖 AI 中文总结:")
            lines.append(paper['ai_summary'])
            if paper.get('highlights'):
                lines.append("")
                lines.append("✨ 亮点:")
                for h in paper['highlights']:
                    lines.append(f"  • {h}")
        else:
            lines.append("📝 摘要:")
            lines.append(self._truncate_text(paper['abstract'], getattr(Config, 'MAX_ABSTRACT_CHARS', 800)))
            if paper.get('full_text_read'):
                lines.append("")
                lines.append("⚠️ AI 总结失败，以上为原文摘要")
        lines.append("")
        lines.append("🔗 链接:")
        lines.append(f"PDF: {paper['pdf_url']}")
        lines.append(f"Arxiv: {paper['arxiv_url']}")
        lines.append("=" * 60)
        lines.append("")
        return "\n".join(lines)

    def _truncate_text(self, text: str, max_length: int) -> str:
        """截断过长的文本，尽量在单词边界处截断"""
        text = text.replace('\n', ' ')
        if len(text) <= max_length:
            return text
        truncated = text[:max_length]
        last_space = truncated.rfind(' ')
        if last_space > 0:
            return truncated[:last_space]
        return truncated

    def run_once(self, test_mode=False):
        """
        单次运行模式 - 用于GitHub Actions
        执行一次任务后立即返回，返回是否成功
        """
        logger.info("🚀 启动单次任务模式（适配GitHub Actions）")
        ok = self.run(test_mode=test_mode)
        logger.info("📤 单次任务执行完毕，进程将退出")
        return ok

def main():
    """主函数 - 根据环境变量决定运行模式"""
    # 验证配置
    try:
        Config.validate()
    except ValueError as e:
        logger.error(f"配置错误: {e}")
        logger.info("请检查环境变量是否配置正确")
        sys.exit(1)

    # 创建实例
    digest = ArxivDailyDigest()

    # 判断运行模式
    # 如果在GitHub Actions中，使用单次运行模式
    # 可以通过环境变量 RUN_IN_CI 或直接判断 GITHUB_ACTIONS 环境变量
    if os.getenv('GITHUB_ACTIONS') == 'true' or os.getenv('RUN_MODE') == 'ci':
        logger.info("检测到CI/CD环境，使用单次运行模式")
        # 在GitHub Actions中，TEST_MODE应该为False
        ok = digest.run_once(test_mode=False)
    else:
        # 本地环境：根据配置决定运行模式
        if Config.TEST_MODE:
            logger.info("运行本地测试模式...")
            ok = digest.run(test_mode=True)
        else:
            # 本地定时模式 - 如果需要的话
            # 注意：这里需要导入schedule库，但为了清晰我建议创建另一个文件
            logger.info("本地环境请使用原来的定时运行模式")
            logger.info("提示：请运行原来的版本或创建新的本地运行脚本")
            # 或者可以选择直接运行一次
            logger.info("本次直接运行一次任务...")
            ok = digest.run_once(test_mode=False)

    # 发送失败时以非零退出码结束，让 GitHub Actions 正确标记运行失败
    sys.exit(0 if ok else 1)

if __name__ == "__main__":
    main()
