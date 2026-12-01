import os
import asyncio
from typing import Dict, Any, Optional
from jinja2 import Template
import logging
from datetime import datetime
import markdown

logger = logging.getLogger(__name__)

class PDFService:
    """Service for rendering HTML to PDF using Playwright."""
    
    def __init__(self, templates_dir: str = "app/templates"):
        self.templates_dir = templates_dir
        os.makedirs(templates_dir, exist_ok=True)

    async def render_html(self, template_name: str, context: Dict[str, Any]) -> str:
        """Render a Jinja2 template with context."""
        template_path = os.path.join(self.templates_dir, template_name)
        if not os.path.exists(template_path):
            raise FileNotFoundError(f"Template {template_name} not found in {self.templates_dir}")
            
        with open(template_path, "r", encoding="utf-8") as f:
            template_content = f.read()
            
        template = Template(template_content)
        return template.render(**context)

    async def generate_pdf(self, html_content: str, output_path: str) -> bool:
        """Generate a PDF from HTML content using Playwright Async API."""
        from playwright.async_api import async_playwright
        try:
            async with async_playwright() as p:
                browser = await p.chromium.launch(headless=True)
                page = await browser.new_page()
                await page.set_content(html_content, wait_until="load", timeout=60000)
                await page.pdf(
                    path=output_path,
                    format="A4",
                    print_background=True,
                    margin={"top": "0", "right": "0", "bottom": "0", "left": "0"}
                )
                await browser.close()
                return True
        except Exception as e:
            logger.error(f"Async PDF Error: {e}")
            import traceback
            with open("c:\\Users\\rajeev\\career_revolution\\debug_pdf_error.log", "a", encoding="utf-8") as f:
                f.write(f"\n--- Async PDF Error at {datetime.now()} ---\n")
                f.write(f"Error: {e}\n")
                f.write(f"Traceback: {traceback.format_exc()}\n")
            return False

    async def create_cv_pdf(self, context: Dict[str, Any], output_path: str) -> bool:
        """Helper to create a CV PDF from the modern template."""
        html = await self.render_html("cv_template_modern.html", context)
        return await self.generate_pdf(html, output_path)

    async def create_cl_pdf(self, context: Dict[str, Any], output_path: str) -> bool:
        """Helper to create a Cover Letter PDF from the modern template."""
        # Convert content from markdown to HTML for proper PDF rendering
        raw_content = context.get('content', '')
        # The labels around the letter follow the letter's own language: a German
        # letter was framed by "To: / RE: Application for / Sincerely," and an
        # English date (2026-11-30). Decided here, where both render paths meet.
        from datetime import datetime
        from app.services.text_language import detect_language, letter_labels, format_letter_date
        language = context.get('language') or detect_language(raw_content)
        context['labels'] = letter_labels(language)
        context['date'] = format_letter_date(language, datetime.now())
        if raw_content:
            context['content'] = markdown.markdown(raw_content)
            
        html = await self.render_html("cl_template_modern.html", context)
        return await self.generate_pdf(html, output_path)
