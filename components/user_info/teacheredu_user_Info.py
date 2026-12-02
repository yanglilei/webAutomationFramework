import asyncio
from dataclasses import dataclass
from operator import indexOf
from typing import Dict, Tuple

from src.frame.base.base_task_node import BasePYNode


@dataclass(init=False)
class TeacherEDUUserInfo(BasePYNode):
    async def prepare_before_first_enter_course(self) -> Tuple[bool, str]:
        project_id = self.node_config.get("node_params", {}).get("project_id", "")
        status, desc = await self._enter_project(project_id)
        if not status:
            return False, desc
        return True, ""

    async def execute(self, context: Dict) -> bool:
        status, msg = await self.prepare_before_first_enter_course()
        if not status:
            self.logger.error(f"获取用户信息失败：{msg}")
            return False
        el_username = await self.get_elem_with_wait_by_css(20, "p.userName")
        username = await el_username.text_content() if el_username else ""
        el_course = await self.get_elem_with_wait_by_xpath(10, "//div[@class='dict']/span[5]")
        course = await el_course.text_content() if el_course else ""
        self.logger.info(f"获取用户信息成功：{username}_{course}")
        self.user_manager.update_learning_status(self.username, f"{username}_{course}")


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