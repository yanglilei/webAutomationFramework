import asyncio
from dataclasses import dataclass
from operator import indexOf
from typing import Dict, Tuple

from src.frame.base.base_task_node import BasePYNode


from src.frame.base.node_result import Decision


@dataclass(init=False)
class TeacherEDUUserInfo(BasePYNode):
    async def prepare_before_first_enter_course(self) -> "Decision":
        project_id = self.node_config.get("node_params", {}).get("project_id", "")
        status, desc = await self._enter_project(project_id)
        if not status:
            return self.fail(desc)
        return self.ready()

    async def execute(self, context: Dict) -> "Decision":
        prepared = await self.prepare_before_first_enter_course()
        if prepared.action != "continue":
            return prepared
        el_username = await self.get_elem_with_wait_by_css(20, "p.userName")
        username = await el_username.text_content() if el_username else ""
        el_course = await self.get_elem_with_wait_by_xpath(10, "//div[@class='dict']/span[5]")
        course = await el_course.text_content() if el_course else ""
        if not username:
            return self.fail("未读取到用户信息")
        self.logger.info("获取用户信息成功")
        if self.user_manager:
            self.user_manager.update_learning_status(self.username, f"{username}_{course}")
        return self.ready()


    async def _enter_project(self, project_id):
        """
        进入项目
        有两种方法：通过点击项目进入，或者直接访问url：https://px.teacheredu.cn/studyPlace/index.html#/stu/index?projectId={project_id}进入
        :param project_id:
        :return:
        """
        xpath = f"//div[@class='projectId' and contains(text(), '{project_id}')]/following-sibling::div[@class='projectOprate']/button" if project_id else "//div[@class='projectOprate']/button[1]"
        btn_enter = await self.get_elem_with_wait_by_xpath(20, xpath)
        if not btn_enter:
            return False, "未找到进入项目按钮"
        await btn_enter.click()
        return True, ""