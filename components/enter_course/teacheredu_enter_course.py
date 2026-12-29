import asyncio
from dataclasses import dataclass, field
from typing import Tuple, Optional
from urllib.parse import urlparse, parse_qs

from playwright.async_api import Page
from tenacity import retry, retry_if_exception_type, stop_after_attempt, wait_fixed

from src.frame.base import BaseEnterCourseTaskNode
from src.frame.common.exceptions import BusinessException


from src.frame.base.node_result import Decision


@dataclass(init=False)
class TeacherEDUEnterCourse(BaseEnterCourseTaskNode):
    """
    教师教育服务平台进入课程（https://px.teacheredu.cn/#/login）
    可配置参数：
        project_id：项目ID
        mode：模式；1-仅学0学时的课程；2-学未达标的课程
    版本：V0.0.1
    """
    course_list_page: Optional[Page] = None
    course_page: Optional[Page] = None
    pt_code: str = ""
    mode: int = 1
    headers: dict = field(default_factory=dict)

    async def handle_response(self, response):
        request = response.request
        if request.url.startswith(
                "https://px.teacheredu.cn/api/newLogin/auto?projectId"):
            self.headers = {"authorization": request.headers.get("authorization"),
                       "visitorid": request.headers.get("visitorid"),
                       "referer": request.headers.get("referer")}

    async def prepare_before_first_enter_course(self) -> "Decision":
        self.course_list_page = None

        self.get_current_page().on("response", self.handle_response)
        # 模式1-仅学0学时的课程；模式2-学未达标的课程
        self.mode = self.node_config.get("node_params", {}).get("mode", 1)
        project_id = self.node_config.get("node_params", {}).get("project_id", "")
        status, desc = await self._enter_project(project_id)
        if not status:
            return self.fail(desc)

        self.course_list_page = self.get_current_page()
        # 点击课程学习
        xpath = "//p[contains(@class, 'menu_item')][./span[@title='课程学习']]"
        btn_course_learning = await self.get_elem_with_wait_by_xpath(20, xpath)
        if not btn_course_learning:
            return self.fail("未找到课程学习按钮")
        await btn_course_learning.click()
        await asyncio.sleep(5)
        self.pt_code = self.get_pt_code(await self.get_current_url())
        return self.ready()

    async def enter_course(self) -> "Decision":
        result = await self._enter_one_course()
        if result.action != "entered":
            return result
        self.set_output_data("course_page", self.course_page)
        return result

    async def handle_after_course_finished(self) -> "Decision":
        await self.switch_to_window(self.course_list_page)
        await self.refresh()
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

    async def _is_need_finished_previous_course(self):
        """
        是否需要完成上一节课
        :return:
        """
        ret = False
        elem_tips = await self.get_elem_with_wait_by_xpath(4, "//div[@class='el-message-box__message']/p")
        if elem_tips and "上次看课退出未点击“结束学习”系统判断为异常退出" in await elem_tips.text_content():
            ret = True
        return ret

    async def _enter_one_course(self):
        """
        进入一节课
        :return:
        """
        btn_enter, course_name = await self._get_first_unread_course()
        if not btn_enter:
            return self.finish("没有找到待学课程，需核对课程列表")

        # await btn_enter.click()
        await self.js_click(btn_enter)
        if await self._is_need_finished_previous_course():
            # 结束上次学习课程的逻辑
            btn_confirm = await self.get_elem_with_wait_by_xpath(2, "//div[@class='el-message-box__btns']/button")
            if btn_confirm:
                await btn_confirm.click()
                # 点击继续观看按钮
                btn_continue = await self.get_elem_by_xpath("//div[@class='continue']//div[@class='right']")
                await self.js_click(btn_continue)
                pages = await self._wait_for_open_new_pages(20,  "index.html#/stu/study")
                if not pages:
                    # 有时候会遇到点击继续观看时，无法观看那个课程的情况（说明该课程已经被取消了），则再次获取新的课程，学习新课程。
                    btn_enter, course_name = await self._get_first_unread_course()
                    if not btn_enter:
                        return self.finish("没有找到待学课程，需核对课程列表")
                    else:
                        await btn_enter.click()
                else:  # 打开了新窗口，进入到新窗口中去结束课程
                    await self.switch_to_window(pages[0])
                    # 结束课程
                    await self._finish_course()
                    # 切换回课程列表页面
                    await self.switch_to_window(self.course_list_page)
                    # 刷新课程列表页面
                    await self.refresh()
                    btn_enter, course_name = await self._get_first_unread_course()
                    if not btn_enter:
                        return self.finish("没有找到待学课程，需核对课程列表")
                    else:
                        await btn_enter.click()

        pages = await self._wait_for_open_new_pages(20, "index.html#/stu/study")
        if not pages:
            # 打开新课程页面失败
            # TODO 后期考虑是否加入重试机制
            self.logger.error(f"打开新课程页面失败：【{course_name}】")
            return self.fail("打开新课程页面失败")
        else:
            self.course_page = pages[0]

        return self.entered(course_name)

    async def _wait_for_open_new_pages(self, wait_time: int, url_key: str) -> list:
        """
        等待打开新页面
        :return:
        """
        pages = []
        while wait_time > 0:
            pages = await self.get_windows_by_url_key(url_key)
            if pages:
                break
            wait_time -= 1
            await asyncio.sleep(1)
        return pages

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


    async def _get_first_unread_course(self):
        """
        获取第一个未学习的课程
        :return:
        """
        if self.mode == 1:
            return await self.find_unfinished_course_mode_one()
        elif self.mode == 2:
            return await self.find_unfinished_course_mode_two()
        else:
            self.logger.error("模式错误，只能为【1】或【2】（1-仅学0学时的课程；2-学未达标的课程）")
            return None, None

    async def find_unfinished_course_mode_one(self):
        btn_xpath = "//div[@class='list-wrap-item mt16'][.//div[@class='bottom']/div[3][.//span[text()='0 ']]][1]//div[@class='top']//div[@class='right']/div[contains(@class, 'h-button')]"
        course_name_xpath = "//div[@class='list-wrap-item mt16'][.//div[@class='bottom']/div[3][.//span[text()='0 ']]][1]//div[@class='top']//div[@class='left']//div[@class='title ellipsis curPoint']"
        btn_enter = await self.get_elem_with_wait_by_xpath(5, btn_xpath)
        if btn_enter:
            el_course_name = await self.get_elem_by_xpath(course_name_xpath)
            return btn_enter, await el_course_name.text_content()

        while not btn_enter:
            # 翻页查找课程
            # 获取下一页按钮
            btn_next = await self.get_elem_with_wait_by_xpath(2,
                                                              "//div[@role='pagination']//button[@class='btn-next is-last']")
            if btn_next and await btn_next.get_attribute("aria-disabled") == "false":
                await btn_next.click()
                btn_enter = await self.get_elem_with_wait_by_xpath(7, btn_xpath)
                if btn_enter:
                    el_course_name = await self.get_elem_by_xpath(course_name_xpath)
                    return btn_enter, await el_course_name.text_content()
            else:
                return None, None

    async def find_unfinished_course_mode_two(self):
        unfinished_course = await self._get_unfinished_course_by_api()
        if not unfinished_course:
            self.logger.error("所有课程都满足时长了，准备退出！")
            return None, None
        return await self.find_target_course(unfinished_course[0], unfinished_course[1])

    def get_pt_code(self, url: str):
        """从url中提取ptCode参数"""
        parse_result = urlparse(url)
        # #后面全部内容在 fragment 属性
        hash_part = parse_result.fragment
        # 解析hash里面的查询字符串
        if "?" in hash_part:
            _, query_str = hash_part.split("?", maxsplit=1)
            params = parse_qs(query_str)
            # parse_qs返回列表，取第一个
            pt_code = params.get("ptCode", [None])[0]
            return pt_code
        return None

    @retry(retry=retry_if_exception_type((Exception)), stop=stop_after_attempt(3),
           wait=wait_fixed(2))
    async def get_course_data(self, page_num=1):
        url = f"https://px.teacheredu.cn/api/newCourse/getStudentNewCourseList"
        headers = self.headers
        # 参数 {"category":1,"courseName":"","currentPage":1,"dimensionId":null,"environmentId":null,"isOption":"","pageSize":10,"ptCode":"34601","stageId":"0","status":null,"subjectId":null}
        payloads = {"category": 1, "courseName": "", "currentPage": page_num, "dimensionId": None, "environmentId": None,
                    "isOption": "", "pageSize": 10, "ptCode": self.pt_code, "stageId": "0", "status": None,
                    "subjectId": None}
        response = await self.context.request.post(url, headers=headers, data=payloads)
        resp_json = await response.json() if response.status == 200 else {}
        course_data = resp_json.get("data", {})
        return course_data

    async def _get_unfinished_course_by_api(self):
        target_course = None
        page_num = 1
        course_data = await self.get_course_data(page_num)
        # 计算还剩多少页
        # 判断当前页是否还有未完成的课程
        for course in course_data.get("list", []):
            if course.get("watchPercentage") != "1":
                target_course = course
                break
        if not target_course:
            page_count = (course_data.get("totalCount") + course_data.get("pageSize") - 1) // course_data.get("pageSize")
            # 翻页获取其他课程
            for _page_num in range(2, page_count+1):
                course_data = await self.get_course_data(_page_num)
                for course in course_data.get("list", []):
                    if course.get("watchPercentage") != "1":
                        target_course = course
                        page_num = _page_num
                        break
                if target_course:
                    break
        return page_num, target_course

    async def find_target_course(self, page_num, target_course):
        """
        寻找目标课程
        :param page_num:
        :param target_course:
        :return:
        """
        btn_enter = None
        course_name = target_course.get('courseName')
        xpath = f"//div[@class='list-wrap-item mt16'][.//div[@class='left']//div[@class='title ellipsis curPoint' and text()='{course_name}']]//div[@class='right']/div[contains(@class, 'h-button')]"
        # 获取当前页码
        el_current_page = await self.get_elem_with_wait_by_xpath(10, "//li[@class='is-active number']", visible=False)
        current_page_num = await el_current_page.text_content()
        current_page_num = int(current_page_num.strip())
        if current_page_num == page_num:
            btn_enter = await self.get_elem_with_wait_by_xpath(2, xpath)
        elif current_page_num < page_num:  # 向下翻页
            btn_next = await self.get_elem_with_wait_by_xpath(2,
                                                              "//div[@role='pagination']//button[@class='btn-next is-last']")
            if btn_next and await btn_next.get_attribute("aria-disabled") == "false":
                await btn_next.click()
                await asyncio.sleep(2)
                btn_enter, course_name = await self.find_target_course(page_num, target_course)
            else:
                self.logger.error(f"翻页结束，找不到该课程：{course_name}")
        else:  # 向前翻页
            btn_prev = await self.get_elem_with_wait_by_xpath(2,
                                                              "//div[@role='pagination']//button[@class='btn-prev is-first']")
            if btn_prev and await btn_prev.get_attribute("aria-disabled") == "false":
                await btn_prev.click()
                await asyncio.sleep(2)
                btn_enter, course_name = await self.find_target_course(page_num, target_course)
            else:
                self.logger.error(f"翻页结束，找不到该课程：{course_name}")
        return btn_enter, course_name
