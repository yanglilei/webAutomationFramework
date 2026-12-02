import asyncio
from dataclasses import dataclass

from src.frame.base import BaseMonitorCourseTaskNode


@dataclass(init=False)
class TeacherEDUMonitorCourse(BaseMonitorCourseTaskNode):

    async def prepare_before_poll_monitor_course(self):
        course_page = self.get_prev_output().get("course_page")
        await self.switch_to_window(course_page)

    async def single_poll_monitor(self):
        # 获取时间
        el_current_learning_duration = await self.get_elem_by_xpath("//div[@class='header']//div[@class='bottom']//div[@class='right']//div[@class='mr30'][1]")
        el_total_learning_duration = await self.get_elem_by_xpath("//div[@class='header']//div[@class='bottom']//div[@class='right']//div[@class='mr30'][2]")
        self.logger.info(f"【{self.course_name}】进度：{await el_current_learning_duration.text_content() if el_total_learning_duration else ''}，{await el_total_learning_duration.text_content() if el_total_learning_duration else ''}")

        await self._handle_pause()
        if await self._is_passed():
            await self._finish_course()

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
                self.terminate("课程已完成")

    async def _is_passed(self):
        """
        是否通过
        :return:
        """
        total_time = 1
        el_total_time = await self.get_elem_by_xpath("//div[@class='mt20'][.//span[text()='课程时长：']]")
        if el_total_time:
            total_time = await el_total_time.text_content()
            total_time = total_time.replace("分钟", "").replace("课程时长：", "").strip()

        learned_time = 0
        el_learned_time = await self.get_elem_by_xpath("//div[@class='header']//div[@class='bottom']//div[@class='right']//div[@class='mr30'][2]/span")
        if el_learned_time:
            learned_time = await el_learned_time.text_content()
            learned_time = learned_time.strip()
            if "分钟" in learned_time:
                learned_time = learned_time.split("分钟")[0].strip()
            # learned_time = learned_time.replace("分钟", "").strip()

        return int(total_time) <= int(learned_time)
        # return True
