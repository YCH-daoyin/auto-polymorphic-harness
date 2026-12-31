import moxxiaoyuPortrait from '../../../../../../examples/mo-xiaoyu/assets/moxxiaoyu-portrait.webp';
import blinkImg from '../../../../../../examples/mo-xiaoyu/assets/mozi-expressions/blink.png';
import speakImg from '../../../../../../examples/mo-xiaoyu/assets/mozi-expressions/speak.png';
import tiredImg from '../../../../../../examples/mo-xiaoyu/assets/mozi-expressions/tired.png';
import aggrievedImg from '../../../../../../examples/mo-xiaoyu/assets/mozi-expressions/aggrieved.png';

/** 墨小鱼个人形态前端配置（开源拆层：个人文案/形象集中于此，通用内核不写死）。 */
export const COMPANION_UI_PROFILE = {
  assistantName: '墨小鱼',
  portraitSrc: moxxiaoyuPortrait,
  modelSrc: '',
  identityNote: '隐缠序 · 墨小鱼',
  routeLabels: {
    companion: '情感陪伴',
    work: '一般工作',
    code: '软件开发',
    design: '视图设计',
  },
} as const;

/** 表情差分（同一角色，仅表情变化；用于眨眼/说话/状态驱动）。 */
export const COMPANION_EXPRESSIONS = {
  neutral: moxxiaoyuPortrait,
  blink: blinkImg,
  speak: speakImg,
  tired: tiredImg,
  aggrieved: aggrievedImg,
} as const;
