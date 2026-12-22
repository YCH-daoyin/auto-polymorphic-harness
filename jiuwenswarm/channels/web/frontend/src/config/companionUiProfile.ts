import moxxiaoyuPortrait from '../../../../../../examples/mo-xiaoyu/assets/moxxiaoyu-portrait.webp';

/** 墨小鱼个人形态前端配置（开源拆层：个人文案/形象集中于此，通用内核不写死）。 */
export const COMPANION_UI_PROFILE = {
  assistantName: '墨小鱼',
  portraitSrc: moxxiaoyuPortrait,
  identityNote: '隐缠序 · 墨小鱼',
  routeLabels: {
    companion: '情感陪伴',
    work: '一般工作',
    code: '软件开发',
    design: '视图设计',
  },
} as const;
