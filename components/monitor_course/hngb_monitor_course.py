from src.frame.base import BaseMonitorCourseTaskNode


from src.frame.base.node_result import Decision


class HNGBMonitorCourse(BaseMonitorCourseTaskNode):

    async def prepare_before_poll_monitor_course(self):
        video_page = self.get_prev_output().get("video_page")
        await self.switch_to_window(video_page)

    async def single_poll_monitor(self):
        # video = await self.get_elem_by_css("div.player-container video")
        # await self.play_video('div.player-container video')
        js = """() => {const video = document.querySelector('div.player-container video');
        if (video != null) {
            if (video.ended) {
                window.close();
                return true              
            }
            if (video.paused) {
                video.play();
            }
        }
        return false;}
        """
        if await self.execute_js(js):
            self.end_poll(self.switch_course("切换专题"))

        js = """() => {
            const video = document.querySelector('div.player-container video');
            if (video != null) {
                return {"current_time": video.currentTime, "total_time": video.duration};
            } else {
                return {"current_time": 0, "total_time": 0};
            }
        }
        """
        val = await self.execute_js(js)
        if message := self.progress_text(val["current_time"], val["total_time"]):
            self.feedback.progress(message)

        return self.keep_monitoring()
