# slider_gap_detector.py
from dataclasses import dataclass, field
from typing import Iterator, List, Optional, Tuple, Union

import cv2
import numpy as np

ImageInput = Union[str, bytes, np.ndarray]


@dataclass
class DetectorConfig:
    """检测参数配置"""
    # 缺口尺寸占图片宽/高的比例范围
    width_ratio_range: Tuple[float, float] = (0.08, 0.35)
    height_ratio_range: Tuple[float, float] = (0.10, 0.50)
    # 宽高比范围
    aspect_ratio_range: Tuple[float, float] = (0.7, 1.4)
    # 最小填充率、最小凸包占比
    min_fill: float = 0.5
    min_solidity: float = 0.75

    # 生成候选轮廓用的多组 Canny 阈值
    canny_thresholds: List[Tuple[int, int]] = field(
        default_factory=lambda: [(20, 60), (50, 150), (100, 200)])
    # 打分用的 Canny 阈值
    score_canny_threshold: Tuple[int, int] = (30, 100)
    # 低饱和度（灰色）区域的 HSV 范围
    gray_hsv_lower: Tuple[int, int, int] = (0, 0, 120)
    gray_hsv_upper: Tuple[int, int, int] = (180, 45, 255)

    # 打分权重（数值越小，惩罚/奖励越强）
    contrast_weight: float = 30.0   # 内外亮度差
    std_weight: float = 10.0        # 内部亮度波动
    sat_weight: float = 40.0        # 内部饱和度


@dataclass
class GapResult:
    """检测结果"""
    x: int          # 缺口左边缘距图片最左侧的距离
    y: int
    width: int
    height: int
    score: float

    @property
    def box(self) -> Tuple[int, int, int, int]:
        return self.x, self.y, self.width, self.height


class SliderGapDetector:
    """滑块验证码缺口检测工具类"""

    def __init__(self, config: Optional[DetectorConfig] = None):
        self.config = config or DetectorConfig()
        self._kernel3 = np.ones((3, 3), np.uint8)
        self._kernel5 = np.ones((5, 5), np.uint8)

    # ------------------------------------------------------------------ #
    # 对外接口
    # ------------------------------------------------------------------ #
    def get_gap_distance(self, image: ImageInput) -> int:
        """返回缺口左边缘距图片最左侧的距离；没识别到时返回 -1"""
        result = self.detect(image)
        return result.x if result else -1

    def detect(self, image: ImageInput,
               debug_path: Optional[str] = None) -> Optional[GapResult]:
        """检测缺口，返回完整结果；没识别到时返回 None"""
        img = self.load_image(image)
        img_h, img_w = img.shape[:2]
        gray = cv2.cvtColor(img, cv2.COLOR_BGR2GRAY)
        hsv = cv2.cvtColor(img, cv2.COLOR_BGR2HSV)
        sat = hsv[:, :, 1]
        edges = self._score_edges(gray)

        best_contour, best_score = None, 0.0
        for c in self._generate_candidates(gray, hsv):
            s = self._score_contour(c, gray, sat, edges, img_w, img_h)
            if s > best_score:
                best_contour, best_score = c, s

        if best_contour is None:
            return None

        x, y, w, h = cv2.boundingRect(best_contour)
        result = GapResult(x, y, w, h, round(best_score, 4))

        if debug_path:
            self.save_debug_image(img, result, debug_path)
        return result

    def get_drag_distance(self, image: ImageInput, display_width: float,
                          slider_offset: float = 0) -> float:
        """
        换算成网页上实际需要拖动的距离
        :param display_width: 背景图在网页上显示的宽度
        :param slider_offset: 滑块拼图初始位置距左侧的距离（按网页显示尺寸）
        :return: 拖动距离；没识别到时返回 -1
        """
        img = self.load_image(image)
        result = self.detect(img)
        if result is None:
            return -1
        scale = display_width / img.shape[1]
        return result.x * scale - slider_offset

    # ------------------------------------------------------------------ #
    # 工具方法
    # ------------------------------------------------------------------ #
    @staticmethod
    def load_image(image: ImageInput) -> np.ndarray:
        """读取图片：支持路径（含中文）、字节、ndarray"""
        if isinstance(image, np.ndarray):
            img = image
        elif isinstance(image, (bytes, bytearray)):
            img = cv2.imdecode(np.frombuffer(image, np.uint8), cv2.IMREAD_COLOR)
        elif isinstance(image, str):
            img = cv2.imdecode(np.fromfile(image, dtype=np.uint8), cv2.IMREAD_COLOR)
        else:
            raise TypeError(f"不支持的图片类型: {type(image)}")

        if img is None:
            raise ValueError("无法读取图片")
        if img.ndim == 2:
            img = cv2.cvtColor(img, cv2.COLOR_GRAY2BGR)
        elif img.shape[2] == 4:
            img = cv2.cvtColor(img, cv2.COLOR_BGRA2BGR)
        return img

    @staticmethod
    def save_debug_image(img: np.ndarray, result: GapResult, path: str) -> None:
        """保存标注了识别结果的调试图"""
        out = img.copy()
        x, y, w, h = result.box
        cv2.rectangle(out, (x, y), (x + w, y + h), (0, 0, 255), 2)
        cv2.putText(out, f"x={x}", (x, max(y - 5, 10)),
                    cv2.FONT_HERSHEY_SIMPLEX, 0.5, (0, 0, 255), 1)
        ext = "." + path.rsplit(".", 1)[-1] if "." in path else ".png"
        cv2.imencode(ext, out)[1].tofile(path)

    # ------------------------------------------------------------------ #
    # 内部实现
    # ------------------------------------------------------------------ #
    def _score_edges(self, gray: np.ndarray) -> np.ndarray:
        """打分用的边缘图（稍微膨胀，容忍 1 像素偏差）"""
        lo, hi = self.config.score_canny_threshold
        edges = cv2.Canny(cv2.GaussianBlur(gray, (3, 3), 0), lo, hi)
        return cv2.dilate(edges, self._kernel3, iterations=1)

    def _generate_candidates(self, gray: np.ndarray,
                             hsv: np.ndarray) -> Iterator[np.ndarray]:
        """用多种方法生成候选轮廓"""
        cfg = self.config
        blur = cv2.GaussianBlur(gray, (3, 3), 0)
        masks = []

        # 1. 多组阈值的 Canny 边缘（主要用于浅色背景）
        for lo, hi in cfg.canny_thresholds:
            e = cv2.Canny(blur, lo, hi)
            masks.append(cv2.morphologyEx(e, cv2.MORPH_CLOSE, self._kernel3, iterations=2))

        # 2. 低饱和度灰色区域（主要用于彩色背景）
        m = cv2.inRange(hsv, cfg.gray_hsv_lower, cfg.gray_hsv_upper)
        m = cv2.morphologyEx(m, cv2.MORPH_OPEN, self._kernel3, iterations=1)
        masks.append(cv2.morphologyEx(m, cv2.MORPH_CLOSE, self._kernel3, iterations=2))

        # 3. 自适应阈值
        th = cv2.adaptiveThreshold(blur, 255, cv2.ADAPTIVE_THRESH_MEAN_C,
                                   cv2.THRESH_BINARY_INV, 15, 5)
        masks.append(cv2.morphologyEx(th, cv2.MORPH_CLOSE, self._kernel3, iterations=1))

        for mask in masks:
            contours = cv2.findContours(mask, cv2.RETR_LIST, cv2.CHAIN_APPROX_NONE)[-2]
            yield from contours

    def _score_contour(self, c: np.ndarray, gray: np.ndarray, sat: np.ndarray,
                       edges: np.ndarray, img_w: int, img_h: int) -> float:
        """给候选轮廓打分，越像缺口分越高；不符合条件返回 0"""
        cfg = self.config
        x, y, w, h = cv2.boundingRect(c)

        # 尺寸与形状过滤
        if not (img_w * cfg.width_ratio_range[0] <= w <= img_w * cfg.width_ratio_range[1]):
            return 0.0
        if not (img_h * cfg.height_ratio_range[0] <= h <= img_h * cfg.height_ratio_range[1]):
            return 0.0
        if not (cfg.aspect_ratio_range[0] <= w / float(h) <= cfg.aspect_ratio_range[1]):
            return 0.0

        area = cv2.contourArea(c)
        fill = area / float(w * h)
        if fill < cfg.min_fill:
            return 0.0
        solidity = area / max(cv2.contourArea(cv2.convexHull(c)), 1.0)
        if solidity < cfg.min_solidity:
            return 0.0

        # 内部区域和外圈区域
        mask = np.zeros(gray.shape, np.uint8)
        cv2.drawContours(mask, [c], -1, 255, -1)
        inner = cv2.erode(mask, self._kernel5, iterations=1)
        outer = cv2.subtract(cv2.dilate(mask, self._kernel5, iterations=1), mask)
        if cv2.countNonZero(inner) < 20 or cv2.countNonZero(outer) < 20:
            return 0.0

        in_mean, in_std = cv2.meanStdDev(gray, mask=inner)
        in_mean, in_std = float(in_mean[0][0]), float(in_std[0][0])
        out_mean = cv2.mean(gray, mask=outer)[0]
        in_sat = cv2.mean(sat, mask=inner)[0]
        contrast = abs(in_mean - out_mean)

        # 轮廓点落在边缘上的比例（缺口边缘锐利，贴合度高）
        pts = c.reshape(-1, 2)
        edge_ratio = float(np.mean(edges[pts[:, 1], pts[:, 0]] > 0))

        return (edge_ratio
                * (1 + contrast / cfg.contrast_weight)   # 内外差异越大越好
                / (1 + in_std / cfg.std_weight)          # 内部越均匀越好
                / (1 + in_sat / cfg.sat_weight)          # 越接近灰色越好
                * fill)


# ---------------------------------------------------------------------- #
# 使用示例
# ---------------------------------------------------------------------- #
if __name__ == "__main__":
    detector = SliderGapDetector()

    for path in ["320583199210177677_1.png", "20261125-234402.png"]:
        # 1. 只要距离
        print(path, "缺口距离:", detector.get_gap_distance(path))

        # 2. 完整结果 + 调试图
        result = detector.detect(path, debug_path="debug_" + path)
        print("  详细结果:", result)

        # 3. 网页拖动距离（假设图片在网页上显示宽度为 280，滑块起点 10）
        print("  拖动距离:", detector.get_drag_distance(path, display_width=280, slider_offset=10))

    # 自定义参数
    custom = SliderGapDetector(DetectorConfig(std_weight=5.0, sat_weight=20.0))
    print("自定义参数结果:", custom.get_gap_distance("20261125-234402.png"))
