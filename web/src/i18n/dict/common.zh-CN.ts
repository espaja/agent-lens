import type { COMMON_EN } from "./common.en";
import type { Paired } from "../paired";

const translated = {
  "common.brand": "Backread",
  "common.topbar.aria": "Backread 导航",
  "common.topbar.navAria": "工作区视图",
  "common.nav.overview": "工作台",
  "common.nav.matters": "事项跟进",
  "common.nav.sessions": "会话记录",
  "common.nav.manage": "工具配置",
  "common.nav.guide": "指南",
  "common.theme.light": "浅色",
  "common.theme.dark": "深色",
  "common.theme.toggleAria": "切换浅色或深色主题",
  "common.lang.en": "EN",
  "common.lang.zh": "中文",
  "common.locale.aria": "切换语言",
  "common.action.close": "关闭",
  "common.action.cancel": "取消",
  "common.action.retry": "重试",
  "common.action.refresh": "刷新",
  "common.action.syncing": "同步中",
  "common.action.copy": "复制",
  "common.action.copyPath": "复制路径",
  "common.action.copied": "已复制",
  "common.action.dismissNotice": "关闭提示",
  "common.status.loading": "加载中...",
  "common.status.unknown": "未知",
} as const;

export const COMMON_ZH_CN: Paired<typeof COMMON_EN, typeof translated> = translated;
