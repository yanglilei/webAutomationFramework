import os
import asyncio
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Dict
from typing import Tuple

from playwright.async_api import Page

from src.frame.base.base_task_node import BasePYNode
from src.utils.doc_utils import DocReader


from src.frame.base.node_result import Decision


@dataclass(init=False)
class YanxiuUploadTask(BasePYNode):
    """
    上传作业
    配置参数：
    area：区域名称，用于区分文件夹名称
    project_name：项目名称
    """
    course_page_window_handle: Page = None
    area: str = ""
    async def prepare_before_first_enter_course(self) -> "Decision":
        self.area = self.node_config.get("node_params", {}).get("area")
        if not self.area:
            return self.fail("请配置地区！")

        # 地区是业务参数，资料根目录由设备维护。限制地区只能是一级子目录。
        root = os.environ.get("MONSTER_YANXIU_RESOURCES", "").strip()
        if not root or Path(self.area).name != self.area or self.area in (".", ".."):
            return self.fail("请核对本机研修网素材目录和地区")
        folder = Path(root) / self.area
        self.summary_article_dir = folder / "summary"
        self.teaching_plan_article_dir = folder / "teaching_plan"

        # 获取第一个未完成的项目
        project_name = self.node_config.get("node_params", {}).get("project_name", "")
        if not project_name:
            return self.fail("请配置项目名称！")
        xpath = f"//div[@class='home-project-pane'][.//div[@class='project-name' and text()='{project_name}']]//div[@class='btn-group']//button"
        btn_enter_project = await self.get_elem_with_wait_by_xpath(10, xpath)
        if not btn_enter_project:
            return self.fail("没找到课程！")
        # 进入课程
        await btn_enter_project.click()
        await self.wait_for_url_changed(re.compile(r"workspace/\d+/"))
        self.course_page_window_handle = self.get_current_page()
        tab_my_learning_status = await self.get_elem_with_wait_by_xpath(10, "//li[.//text()='我的学情']")
        if not tab_my_learning_status:
            return self.fail("没找到我的学情！")
        await tab_my_learning_status.click()

        return self.ready()

    async def execute(self, context: Dict) -> "Decision":
        task_result = ""
        prepared = await self.prepare_before_first_enter_course()
        if prepared.action != "continue":
            return prepared

        status, desc = await self.upload_summary()
        if not status:
            self.logger.error(f"用户【{self.username}】上传培训总结失败！")
            return self.fail(self.node_result.get("error_msg") or "节点执行失败")
        task_result += "培训总结-上传成功；"
        self.logger.info(f"用户【{self.username}】上传培训总结成功！")

        await self.close_other_windows(self.course_page_window_handle)

        status, desc = await self.upload_teaching_plan()
        if not status:
            self.logger.error(f"用户【{self.username}】上传教学计划失败！")
            return self.fail(self.node_result.get("error_msg") or "节点执行失败")
        self.logger.info(f"用户【{self.username}】上传教学计划成功！")
        task_result += "教学计划-上传成功；"

        if self.user_manager:
            self.user_manager.update_record_by_username(self.username, {4: task_result})
        return self.ready()

    async def upload_summary(self):
        # 上传培训总结
        file_name = self.find_target_file(self.summary_article_dir, self.username)
        if not file_name:
            return False, "没找到培训总结！"
        title, paragraphs = DocReader.read_docx(file_name)
        contents = "".join([f"<p>{paragraph}</p>" for paragraph in paragraphs])

        xpath = "//div[contains(@class, 'tool-card')][.//div[@class='left'][.//p[text()='培训总结']]][.//div[@class='right']/span[text()=0]]"
        btn_upload_task = await self.get_elem_with_wait_by_xpath(15, xpath)
        if not btn_upload_task:
            self.logger.info(f"用户【{self.username}】培训总结已合格！")
            return True, "培训总结已合格"
        await btn_upload_task.click()
        await asyncio.sleep(3)
        await self.switch_to_window_by_url_key("homework/list/member")
        await self._upload_task(title, contents)

        return True, "上传培训总结成功！"

    async def upload_teaching_plan(self):
        # 上传培训总结
        file_name = self.find_target_file(self.teaching_plan_article_dir, self.username)
        if not file_name:
            return False, "没找到教学计划！"
        title, paragraphs = DocReader.read_docx(file_name)
        contents = "".join([f"<p>{paragraph}</p>" for paragraph in paragraphs])

        xpath = "//div[contains(@class, 'tool-card')][.//div[@class='left'][.//p[text()='教学设计']]][.//div[@class='right']/span[text()=0]]"
        btn_upload_task = await self.get_elem_with_wait_by_xpath(15, xpath)
        if not btn_upload_task:
            self.logger.info(f"用户【{self.username}】教学计划已合格！")
            return True, "教学计划已合格"
        await btn_upload_task.click()
        await asyncio.sleep(3)
        await self.switch_to_window_by_url_key("homework/list/member")
        await self._upload_task(title, contents)

        return True, "上传教学计划成功！"

    async def _upload_task(self, title, content):
        btn_do_task = await self.get_elem_with_wait_by_xpath(10, "//div[@class='entity-user-action']/button")
        await btn_do_task.click()
        await asyncio.sleep(3)
        await self.switch_to_window_by_url_key("homework/detail/member")
        btn_do_task = await self.get_elem_with_wait_by_xpath(10, "//div[@class='tools-homework-bottom']//button")
        await btn_do_task.click()
        input_title = await self.get_elem_with_wait_by_xpath(10, "//input[@class='el-input__inner']")
        input_content = await self.get_elem_with_wait_by_xpath(10, "//body[@id='tinymce']", iframe=self.switch_to_frame(
            "iframe.tox-edit-area__iframe"))
        await input_title.fill(title)
        await self.execute_js(f"elem=>elem.innerHTML=`{content}`", locator=input_content)
        btn_confirm = await self.get_elem_with_wait_by_xpath(10, "//button[./span[text()='确定']]")
        await btn_confirm.click()
        await asyncio.sleep(2)

    def find_target_file(self, dir_name: Path, file_name):
        for file in dir_name.iterdir():
            if file.name.startswith(file_name):
                return file
        return None
