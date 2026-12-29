import asyncio
from dataclasses import dataclass

from src.frame.base import BaseMonitorCourseTaskNode


from src.frame.base.node_result import Decision


@dataclass(init=False)
class TeacherEDUMonitorCourse(BaseMonitorCourseTaskNode):

    async def prepare_before_poll_monitor_course(self):
        course_page = self.get_prev_output().get("course_page")
        await self.switch_to_window(course_page)

    async def single_poll_monitor(self):
        # 沿用平台用于判断结束的两个字段。每轮只采集一次，避免已学和总时长对调。
        learned, total = await self._read_minutes()
        if message := self.progress_text(learned, total, unit="minutes", name=self.course_name):
            self.feedback.progress(message)

        await self._handle_pause()
        if total is not None and total > 0 and learned is not None and learned >= total:
            await self._finish_course()

        return self.keep_monitoring()

    async def _handle_pause(self):
        btn_confirm = await self.get_elem_by_xpath("//div[@class='el-message-box__btns']/button[./span[text()='确定']]")
        if btn_confirm:
            await btn_confirm.click()

    async def _finish_course(self):
        """
        结束学习课程
        :return:
        """
        btn_finished = await self.get_elem_with_wait_by_xpath(10, "//div[@class='btn' and text()='结束学习']")
        if btn_finished:
            await btn_finished.click()
            btn_confirm = await self.get_elem_with_wait_by_xpath(10, "//div[@class='el-message-box__btns']/button[./span[text()='确定']]")
            while btn_confirm:  # 可能会出现多次确定，比如：保存进度失败的时候会出现2次确定
                await btn_confirm.click()
                await asyncio.sleep(2)  # 等待2秒后再获取，避免上一个还没消失获取到同一个按钮
                btn_confirm = await self.get_elem_with_wait_by_xpath(2, "//div[@class='el-message-box__btns']/button[./span[text()='确定']]")
            else:
                self.end_poll(self.switch_course("切换专题"))

    async def _read_minutes(self):
        """只认明确的分钟数。页面刷新时若缺失读数，不补零或伪造总时长。"""
        import re

        async def read_number(xpath):
            element = await self.get_elem_by_xpath(xpath)
            if not element:
                return None
            text = (await element.text_content() or "").strip()
            match = re.fullmatch(r"(?:课程时长|已学时长|学习时长)?[：: ]*([0-9]+(?:[.][0-9]+)?)\s*(?:分钟)?", text)
            return float(match[1]) if match else None

        total = await read_number("//div[@class='mt20'][.//span[text()='课程时长：']]")
        learned = await read_number(
            "//div[@class='header']//div[@class='bottom']//div[@class='right']//div[@class='mr30'][2]/span")
        return learned, total
