import asyncio
import random
from dataclasses import dataclass, field
from pathlib import Path
from typing import Tuple

from src.frame.base import BaseLoginTaskNode
from src.frame.common.exceptions import BusinessException
from src.frame.common.qt_log_redirector import LOG
from src.utils import base64_to_image
from src.utils.slider_gap_detector import SliderGapDetector
from src.utils.slider_verify_utils import SliderVerifyUtils
from src.utils.sys_path_utils import SysPathUtils


from src.frame.base.node_result import Decision


@dataclass(init=False)
class TeacherEDULogin(BaseLoginTaskNode):
    """
    教师教育服务平台（https://px.teacheredu.cn/#/login）
    可配置参数：
    is_update_user_info（是否更新用户信息）：true-获取用户信息更新到表格中；false-不更新到表格中
    版本：V0.0.1
    """
    slider_img_path: str = ""
    background_img_path: str = ""
    user_info: dict = field(default_factory=dict)

    def set_up(self):
        slider_img_dir = self._create_slider_verify_img_dir()
        self.slider_img_path: str = str(slider_img_dir.joinpath(self.username + "_2.png"))
        self.background_img_path: str = str(slider_img_dir.joinpath(self.username + "_1.png"))

    default_login_url = "https://px.teacheredu.cn/#/login"

    async def do_login(self) -> "Decision":
        # self.get_current_page().on("request", self.handle_request)
        ret = await self._start_login()
        is_get_user_info = self.node_config.get("node_params", {}).get("is_update_user_info", False)
        if is_get_user_info:
            if self.user_manager:
                self.user_manager.update_record_by_username(self.username, {2: self.user_info.get("real_name"), 3: self.user_info.get("school")})
        return self.migrated_login((ret))

    async def _start_login(self):
        ret = True, "登录成功"
        # 先进行滑块验证
        if not await self._slider_verify():
            raise BusinessException("滑块验证失败")

        username_input = await self.get_elem_with_wait_by_xpath(20, "//input[@class='el-input__inner' and @type='text']")
        if not username_input:
            return False, "用户名输入框找不到"
        password_input = await self.get_elem_by_xpath("//input[@class='el-input__inner' and @type='password']")
        if not password_input:
            return False, "密码输入框找不到"
        await username_input.fill(self.username)
        await asyncio.sleep(random.randint(1, 3))
        await password_input.fill(self.password)
        await asyncio.sleep(random.randint(1, 2))

        login_btn = await self.get_elem_by_xpath("//div[text()='立即登录']")
        if not login_btn:
            return False, "登录按钮找不到到"

        try:
            await login_btn.click()
        except Exception:
            LOG.exception("点击登录按钮失败：")
            raise BusinessException("点击登录按钮失败")
        else:
            fail_tips = await self.get_elem_with_wait_by_xpath(3, "//p[@class='el-message__content']")
            if fail_tips:
                # 登录失败
                ret = False, await fail_tips.text_content()

        return ret

    async def _slider_verify(self):
        """
        滑块验证
        :return:
        """
        ret = False
        count = 0
        while True:
            if count == 20:
                LOG.error("滑块验证码，验证失败达20次，请人工介入检查")
                ret = False
                break

            count = count + 1
            back_ground_img_elem = await self.get_elem_with_wait_by_xpath(10, "//img[@class='imgB']", visible=False)
            try:
                base64_to_image(await back_ground_img_elem.get_attribute("src"), self.background_img_path)
                btn_slider = await self.get_elem_by_xpath("//div[@class='handler handler_bg']")
                # 计算滑块到缺口的距离
                try:
                    detector = SliderGapDetector()
                    x = detector.get_gap_distance(self.background_img_path)
                except:
                    LOG.error("计算滑块和缺口的距离失败，原因：", exc_info=True)
                    ret = False
                    break

                # 实际移动的距离=该方法计算出的距离/缩放比例 - 滑块的起始距离
                move_x = x-6
                page = self.get_current_page()
                await SliderVerifyUtils.move_slider_slowly_pw_version(move_x, btn_slider, page)
                elem_verify_ok = await self.get_elem_with_wait_by_xpath(4, "//div[contains(@class, 'handler_ok_bg')]")

                if elem_verify_ok:
                    # 验证成功
                    LOG.info(f"滑块验证成功")
                    ret = True
                    break
                else:
                    # 验证失败，刷新验证码
                    LOG.error(f"滑块验证失败，开始重试，重试次数：{count}")
                    await self.screenshot(Path(SysPathUtils.get_tmp_file_dir(), f"{self.username}_{count}.png"))
                    # 刷新页面后滑块验证码才能跟着刷新
                    await self.refresh()
                    await asyncio.sleep(2)

            except Exception as e:
                LOG.error(f"滑块验证失败：{str(e)}，开始重试！")
        return ret

    async def handle_week_password_alert(self):
        alert = await self.get_elem_with_wait_by_xpath(3, "//div[@id='modify__tips_wrapper']")
        if alert:
            skip_btn = await self.get_elem_by_xpath("//button[@id='cancel_sdk']")
            try:
                await skip_btn.click()
            except Exception:
                LOG.error("忽略弱密码提示失败，登录失败")
                raise BusinessException("忽略弱密码提示失败")

    async def handle_accept_agreement(self):
        accept_btn = await self.get_elem_with_wait_by_xpath(3, "//button[@id='gotologon_sdk']")
        if accept_btn:
            try:
                await accept_btn.click()
            except Exception:
                LOG.error("同意更新协议失败")
                raise BusinessException("同意更新协议失败")

    def _create_slider_verify_img_dir(self) -> Path:
        tmp_dir = Path(SysPathUtils.get_root_dir(), "tmp")
        tmp_dir.mkdir(parents=True, exist_ok=True)
        return tmp_dir
