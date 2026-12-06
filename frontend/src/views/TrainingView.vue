<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, ref } from 'vue'
import { get } from '@/api/client'
import TrainingProgressPanel from '@/components/training/TrainingProgressPanel.vue'
import DiagnosticPanel from '@/components/training/DiagnosticPanel.vue'
import ArchitectureStudyPanel from '@/components/training/ArchitectureStudyPanel.vue'
import FlLearningStudyPanel from '@/components/training/FlLearningStudyPanel.vue'
import type { TrainingProgress } from '@/components/training/types'

interface Resource { peak_reserved_gib?: number; peak_rss_gib?: number; available_ram_gib?: number }
interface Run { id: string; state: string; completed_epoch: number; active_epoch?: number; best_epoch?: number; best_validation_dice?: number; error?: string; updated_utc?: string; images_processed?: number; train_images?: number; resource?: Resource }
interface Phase { id: string; name: string; state: string; gate: string }
interface Forecast { id: string; model: string; validation?: { pr_auc_ap: number; tss: number; brier: number }; test?: { pr_auc_ap: number; tss: number; brier: number; n: number }; state: string; mode?: string }
interface ResearchScore { matched:number; unmatched:number; unmatched_references:number; reference_precision?:number; recall?:number }
interface ResearchStatus { state:string; completed_epoch:number; active_epoch?:number; images_processed?:number; train_images?:number; error?:string }
interface ResearchArm { label:string; status:ResearchStatus; score?:ResearchScore }
interface WeakFieldTrial { score:ResearchScore; gained:number; lost:number; recovered_no_overlap:number; passes_gate:boolean }
interface ArWeakField { misses:number; measured:number; surround:{measured:number;gain_at_least_50_gauss:number}; trials:Record<string,WeakFieldTrial>; replications:(WeakFieldTrial & {seed:string})[]; quiet?:{images:number;baseline:number;enhanced:number} }
interface ArDualView { status:{state:string;stage?:string;evaluated?:number;total?:number;error?:string}; baseline?:ResearchScore; results?:Record<string,{score:ResearchScore;gained:number;lost:number;review_candidates:number;unmatched_plus_review:number;passes_automatic_gate:boolean}>; quiet?:Record<string,{images_with_automatic:number;images_with_review:number}>; quiet_images?:number; growth?:Record<string,{score:ResearchScore;gained:number;lost:number;passes_gate:boolean}> }
interface ArWeakTrain { arms:(ResearchArm & {quiet_images?:number;quiet_candidate_images?:number})[]; epochs:number; progress:{error?:string}; comparison:{state?:string;passes_vs_frozen?:boolean;passes_vs_control?:boolean;quiet_no_increase_vs_enhanced?:boolean} }
interface ArLocalRoi { corpus:Record<string,{crops:number}>; training:Record<string,{steps:number;epochs:number}>; results:Record<string,{score:ResearchScore;gained:number;lost:number;passes_gate:boolean;quiet_candidate_images:number}>; quiet_images?:number }
interface ArSelectionScore { score:ResearchScore;gained:number;lost:number;passes_gate:boolean;anchors_for_review?:number }
interface ArObservationGroup { cases:number;bilateral_measured:number;bilateral_magnetic_screen:number;with_nearby_srs_either:number;continuum_states:Record<string,number> }
interface ArEvidencePolicy { score:ResearchScore;manual_review:number;unmatched_plus_review:number }
interface ArEvidenceReview { groups:Record<string,ArObservationGroup>; hours:number; policy?:Record<string,ArEvidencePolicy>; tracked_patches?:Record<string,Record<string,number>> }
interface ArGlobalSelection { baseline:ResearchScore; global_selection:ResearchScore; held_policy:object|null; oracle_preserving_matches:number; remaining_error_types:Record<string,number> }
interface ArInstanceCenter { status:{state:string;epoch?:number;epochs?:number;batch?:number;batches?:number;cohort?:string;images?:number;total?:number}; result?:{proposal_score:ArSelectionScore;standalone:ResearchScore;passes_gate:boolean;selected_on_hold:number|null}; missed_geometry?:{references:number;perfect_ellipse_passes_both:number;center_at_half_in_central_box:number}; field_summary?:{count:number;local_surround:{measured:number;gain_at_least_50_gauss:number}} }
interface CoverageGroup { regions:number; dates:number; registered_noaa:number }
interface ArCoverage {
  sets: Record<string,{images:number;by_target:Record<string,CoverageGroup>}>
  identity_check?: {srs_projected_within_12px:number;srs_projected_pairs:number;by_continuum_state:Record<string,number>}
  local_display?: {baseline:ResearchScore;results:Record<string,ArSelectionScore & {complete_misses_recovered:number}>}
  matched_training: {epochs?:number;arms:{arm:string;status:ResearchStatus;coverage:Record<string,number>;development?:ResearchScore}[];progress:{state?:string;error?:string};result:{state?:string;passes_gate?:boolean};groups?:Record<string,{references:number;control_found:number;targeted_found:number}>}
}
interface ArShapeArm { score:ResearchScore;gained:number;lost:number;recovered_complete_misses?:number }
interface FitsBoundaryScores {
  images:number
  baseline:ResearchScore
  arms:Record<string,ArShapeArm>
}
interface FitsBoundaryReplay {
  hold:{paired:FitsBoundaryScores}
  development:{images:number;paired:FitsBoundaryScores;strata:Record<string, Record<string,number>>}
  growth_passed_hold:boolean
}
interface NativeProposalEvaluation {
  images:number
  baseline:ResearchScore
  trials:Record<string,ArShapeArm & {tiny_gained:number;zero_overlap_gained:number;added:number;eligible:boolean}>
}
interface NativeProposalReport {
  status:{state?:string;phase?:string;arm?:string;epoch?:number;completed_epoch?:number;step?:number;steps?:number;processed?:number;total?:number;error?:string}
  fit_images:number
  hold_images:number
  epochs:number
  updates:number
  result?:{hold:NativeProposalEvaluation;development?:NativeProposalEvaluation}
}
interface CandidateConsensusSplit {
  images:number
  baseline:ResearchScore
  arms:Record<string,ArShapeArm & {joins:number}>
}
interface SharpGuardScores {
  images:number
  baseline:ResearchScore
  result:ResearchScore
  gained:number
  lost:number
  passed:boolean
}
interface SharpNeighborScores {
  images:number
  guarded:ResearchScore
  result:ResearchScore
  proposed:number
  joins:number
  gained:number
  lost:number
  passes_vs_original:boolean
  passes_vs_guarded:boolean
}
interface ArPublishedShape {
  source_replay:{baseline:ResearchScore;arms:Record<string,ArShapeArm>;reference_window_diagnostic:Record<string,number>}
  anchored_replay?:{arms:Record<string,ArShapeArm>}
  approved:boolean
  new_training?:{numbered_candidates:number;candidate_states:Record<string,number>;observation_states:Record<string,number>;both_comparable:number;approved_training_references:number}
  new_training_pairs?:Record<string,number>
  new_training_overlap?:Record<string,number>
  new_training_sharp_priority?:Record<string,number>
}
interface ArRecognitionComparison {
  fragments?:{
    baseline:ResearchScore
    development:Record<string,ArShapeArm>
    transfer?:{accepted:string[];development:{arms:Record<string,ArShapeArm>};transfer:{images:number;baseline:ResearchScore;arms:Record<string,ArShapeArm>}}
    cases:{date:string;reference:number;asset:string;rule:string;event:string}[]
    acceptance_cases?:{date:string;reference:number;asset:string;reason:string}[]
    replication:{state?:string;seed?:number;processed?:number;total?:number;error?:string}
    replicas:Record<string,ArShapeArm & {passes_paired_gate:boolean;passes_original_gate:boolean}>
    stability?:{groups:Record<string,{every_seed:number;never_matched:number}>}
    native?:{images:number}
    residuals?:{misses:Record<string,number>}
    previous_day?:{availability:Record<string,number>;arms:Record<string,ArShapeArm & {added:number;eligible:boolean}>}
    split_trial?:{hold:{gained:number;lost:number;splits:number};hold_passed:boolean}
    grouping?: Record<string,{development?:ArShapeArm;passes_gate?:boolean}>
    grouping_capacity?:{rules:{up_to_four:{recovered:number;unmatched_removed:number}}}
    grouping_cases?:{date:string;reference:number;outcome:string;after_reference_coverage:number;after_candidate_coverage:number;asset:string}[]
    reference_review?:{frames:number;groups:number;priority_frames:number;approved_training_references:number}
    fresh_reference_review?:{
      status:{state:string;processed?:number;total?:number}
      result?:{frames:number;groups:number;priority_frames:number;weak_small_frames:number;weak_limb_frames:number;approved_training_references:number}
    }
    compact_reference_review?:{
      status:{state:string;processed?:number;total?:number}
      result?:{frames:number;groups:number;limb_frames:number}
    }
    unlabelled_core_probe?:{images:number;rates:Record<string,{single_candidate_covers_most?:number;zero_overlap?:number}>}
    fits_boundary_replay?:FitsBoundaryReplay
    native_proposal?:NativeProposalReport
    candidate_consensus?:{selected:string[];hold:CandidateConsensusSplit;review:{candidates:number;images:number;priority:Record<string,number>;with_model_support:number}}
    candidate_gallery_ready?:boolean
    split_transfer?:{transfer:CandidateConsensusSplit;development?:CandidateConsensusSplit}
    hourly_review?:{groups:Record<string,{planned_cases:number;cases_with_two_measured_frames:number;two_sided_supported:number}>}
    hourly_bulletin?:{groups:Record<string,Record<string,number>>}
    human_workbench?:{cases:number;tasks:number;verified_human_pairs:number}
    supported_split?:{hold:{images:number;baseline:ResearchScore;arms:Record<string,ArShapeArm & {splits:number}>};selected:string[]}
    split_gallery_ready?:boolean
    sharp_split_identity?:{records:number;groups:Record<string,Record<string,number>>}
    sharp_guard_hold?:SharpGuardScores
    sharp_guard_development?:SharpGuardScores
    compact_hold?:{state:string}
    sharp_neighbor_joins?:{hold:SharpNeighborScores;development?:SharpNeighborScores}
    sharp_neighbor_gallery_ready?:boolean
    physical_growth_ready?:boolean
    review_trajectory?:{frames:number;numbered_groups:number;adjacent_projection_pairs:number}
    persistent_coverage?:{
      training:Record<string,{images:number;targets:Record<string,{regions:number;dates:number;distinct_noaa:number}>}>
      repeated_misses:Record<string,number>
    }
    polarity_replay?:{development?:{arms:Record<string,ArShapeArm & {actions:number}>}}
    polarity_training?:{
      status:{state:string;error?:string;processed?:number;total?:number}
      run?:ResearchStatus
      result?:{results:Record<string,{gained:number;lost:number;eligible:boolean;scores:Record<string,ResearchScore>;
        baseline_native_only_matches?:number;baseline_reversed_only_matches?:number;
        native_only_matches:number;reversed_only_matches:number}>}
    }
    novel_noaa?:{
      cohort?:{replacements:number;new_hard_noaa:number;training_images_per_arm:number}
      status:{state?:string;arm?:string;error?:string;processed?:number;total?:number}
      runs:Record<string,ResearchStatus|null>
      result?:{results:Record<string,{versus_control:ArShapeArm & {baseline:ResearchScore};
        versus_frozen:ArShapeArm & {baseline:ResearchScore};eligible:boolean}>}
    }
    piece_training?:{
      status:{state:string;error?:string;processed?:number;total?:number}
      run?:ResearchStatus
      result?:{results:Record<string,ArShapeArm & {eligible:boolean}>}
      checkpoint_review?:{best_dice_epoch:number;best_dice_on_hold:ArShapeArm;shared_recoveries:number}
    }
    domain_trial?:{status:{state:string;error?:string};epoch:number;result?:{results:Record<string,ArShapeArm & {baseline:ResearchScore}>;proceed:boolean}}
  }
  phase?:{status:{state:string;split?:string;processed?:number;total?:number;error?:string};development?:{baseline:ResearchScore;arms:Record<string,ArSelectionScore & {recovered_complete_misses:number}>};passed?:string[]}
  signal?:{references:number;inside_and_measured:number;retention_median:number|null;retention_below_half:number}
  instances?:{status:{state:string;error?:string};epochs?:number;arms:{arm:string;status:ResearchStatus;score?:ResearchScore}[];paired?:{gained:number;lost:number;complete_recovered:number};passed?:boolean}
  guard?:{status:{state:string;part?:string;processed?:number;total?:number;error?:string};development?:{arms:Record<string,ArShapeArm>};passed?:string[]}
  filter?:{status:{state:string;stage?:string;processed?:number;total?:number;error?:string};hold?:{matched:number;unmatched:number;review:number};result?:{development:ResearchScore;gained:number;lost:number;review:number;quiet_screen_images:number;quiet_with_review:number;passes_gate:boolean}}
  seed_gate?:{status:{state:string;stage?:string;processed?:number;total?:number;error?:string};results?:Record<string,ArShapeArm & {hold_qualified:boolean;quiet_images_with_candidates:number}>;passed?:string[]}
  hard_background?:{
    status:{state:string;processed?:number;total?:number;error?:string}
    result?:{images:number;candidate_roles:Record<string,number>;small_reference_roles:Record<string,number>}
    extent?:{causes:Record<string,number>;label_guided_local_core_pass:number}
    identity?:{cases:number;cases_with_both_bulletins:number;cases_with_nearby_positions:number}
    evidence?:{
      status:{state:string;processed?:number;total?:number;error?:string}
      result?:{aligned_cases:number;cases:number;continuum_geom_supported:number;bilateral_measured:number;confirmed_backgrounds:number;case_states:Record<string,number>}
    }
  }
  small_extent?:{
    status:{state:string;split?:string;error?:string}
    run?:ResearchStatus
    evaluated?:Record<string,{baseline:ResearchScore;result:{score:ResearchScore};small_baseline:number;small_result:number}>
    passed?:boolean
  }
  extent_guard?:{
    status:{state:string;stage?:string;processed?:number;total?:number;error?:string}
    result?:{development?:Record<string,{score:ResearchScore;gained:number;lost:number;actions:number;small_before:number;small_after:number}>;historical_quiet_with_candidates?:number;historical_quiet_count?:number;passed?:string[]}
    review?:{cases:number;by_source:Record<string,{lost:Record<string,number>}>}
  }
  field_evidence?:{
    status:{state:string;stage?:string;processed?:number;total?:number;error?:string}
    result?:{parts:Record<string,{images:number;images_with_fields:number;outside_verified_disk:number;candidate_states:Record<string,number>}>}
    policy?:{baseline:ResearchScore;common_candidate_discrimination:Record<string,{candidates:number;point_ap:Record<string,number>;paired_ci_95:number[]|null}>;outcomes:Record<string,{score:ResearchScore;review:number;remaining_work:number;confirmed_background:number;passes_gate:boolean}>}
    review?:{candidates:number;reports:Record<string,{projected:number;nearby:number}>;original_matches_deferred:unknown[]}
    candidate_audit?:{unmatched:number;missed:number;unmatched_causes:Record<string,number>;miss_causes:Record<string,number>}
    fragment_opportunity?:{fragmented:number;area_feasible:number;box_gaps_within:Record<string,number>}
  }
}
interface ArResearch { epochs:number; updates_per_epoch:number; error?:string; compute_revision?:string; extent?:{score:ResearchScore;replications:number}; arms:(ResearchArm & {images:number})[]; boundary?:{arms:ResearchArm[];epochs:number;error?:string;passed?:boolean}; weak_field?:ArWeakField; dual_view?:ArDualView; weak_train?:ArWeakTrain; local_roi?:ArLocalRoi; local_growth?:Record<string,ArSelectionScore>; view_selection?:Record<string,ArSelectionScore>; three_view_evidence?:ArEvidenceReview; global_selection?:ArGlobalSelection; instance_center?:ArInstanceCenter; training_coverage?:ArCoverage; published_shape?:ArPublishedShape; recognition_comparison?:ArRecognitionComparison; context:{status:ResearchStatus;result?:Record<string,ResearchScore>;eligible_for_seed_replication?:boolean} }
interface Summary { ar_research?:ArResearch; improvement_study?:ImprovementStudy; localization_audit?:LocalizationAudit; test_results?:TestResults; available: boolean; experiment?: string; phases?: Phase[]; runs: Run[]; completed?: number; total?: number; approved_completed?:number; approved_total?:number; deferred_total?:number; test_unlocked?: boolean; forecast?: Forecast[]; forecast_revision?: string; gates?: Record<string, { state: string; reason: string }>; notice?: string; progress?: TrainingProgress }
interface Metric { epoch: number; train_loss: number; validation: { dice: number; loss: number }; seconds: number }
interface TestResults {groups:{group:string;seeds:number;dice_mean:number;dice_sd:number;precision_mean:number;recall_mean:number;images:number}[]}
interface LocalizationAudit { models:Record<string,{images:number;reference_coverage:{reference:number;zero_overlap:number;half_covered_fraction:number};'box_iou_0.5':{precision:number;recall:number};predicted_components_without_reference_overlap:number}> }
interface StudyDecision {gate_passed:boolean;models:Record<string,{metrics:{dice:number};localization:{reference_coverage:{reference:number;zero_overlap:number;half_covered_fraction:number}}}>}
interface ImprovementStudy {decision?:StudyDecision;title:string;scope:string;evaluation_label?:string;active_run:string;budget:string;next_gate:string;status:{state:string;completed_epoch?:number;best_validation_dice?:number;reason?:string;error?:string};history:{epoch:number;train_loss:number;dice:number;seconds:number}[]}
interface Detail { config: Record<string, unknown>; metrics: Metric[]; status: Run }
const data = ref<Summary>(), detail = ref<Detail>(), error = ref(''), loading = ref(false)
const category = ref('all'), filter = ref('all'), selected = ref('')
const followCurrent = ref(true)
const labels: Record<string, string> = { deferred:'已暂缓', not_started: '待运行', running: '运行中', completed: '已完成', paused: '已暂停', failed: '失败', resource_failed: '资源未达标', needs_verification: '需核对进程', partial: '部分完成', pending: '待推进', blocked: '等待条件', ready: '已就绪', research_only: '仅限研究' }
const arTrials:Record<string,string> = { unet:'全量 U-Net', context:'全日面上下文候选', unet_short_gap:'全量 U-Net 加短缝连接', context_short_gap:'上下文候选加短缝连接', historical_short_gap:'现用模型加短缝连接', contrast:'弱对比增强', contrast_stronger:'更强的对比增强', supported_addition:'两种增强共同支持的补检' }
const fieldMappings:Record<string,string> = {linear_500:'实测磁场 · 线性映射',asinh_review:'实测磁场 · 弱场增强'}
const nativeArArms:Record<string,string> = {averaged:'4×4 均值对照',native:'保留原像素细节'}
const nativeArStates:Record<string,string> = {running:'运行中',completed:'已完成',paused:'已保存并暂停',failed:'运行失败',needs_verification:'进程待核对'}
const candidateReviewGroups:Record<string,string> = {verified_active_context:'磁场持续且有邻近通报',persistent_unassigned:'有持续磁结构，归属待核对',reference_boundary:'与公开轮廓有重叠，核对边界',model_agreement_only:'多个权重得到相近轮廓',insufficient_evidence:'当前证据不足'}
const consensusArms:Record<string,string> = {geometry:'按候选几何归组',protect_separate:'两套权重支持分开时保留原候选',require_joint:'要求共同轮廓且无分开证据',joint_override:'优先归组一致支持的候选',guard:'保留只有一套权重支持分开的候选'}
const hourlyLabels:Record<string,string> = {review:'优先核对的候选',lost:'旧归组丢失原匹配',gained:'旧归组找回参考区域'}
const supportedSplitLabels:Record<string,string> = {single_view:'一套权重支持两个轮廓',repeated_views:'两套权重支持同样两个轮廓'}
const fieldGroups:Record<string,string> = {small:'小区域（少于 256 像素）',limb:'日面边缘（距中心至少 0.9 日面半径）',weak:'弱场（区域内绝对场强 P95 不超过 200 G）'}
const dualTrials:Record<string,string> = { enhanced_review:'增强图候选分流', guarded_shape:'允许换用原图轮廓', guarded_shape_review:'轮廓替换与复核分流', enhanced_support:'按增强图补全轮廓', dual_view_support:'按两图共同支持补全轮廓' }
const dualStages:Record<string,string> = { fit:'训练图候选提取',hold:'阈值核验',development:'开发集复算' }
const roiLabels:Record<string,string> = { probability_and_seed:'仅候选范围与模型分数',magnetogram_probability_and_seed:'加入从原图裁出的局部磁图' }
const selectionLabels:Record<string,string> = { geometry:'仅按候选几何增补',magnetogram:'结合局部磁图增补',concordant:'对其他权重的候选要求交叉支持',all_ranked:'所有候选共同排序',anchor_replace:'保留主权重，仅替换共同支持的轮廓',anchor_replace_and_add:'替换轮廓并补充独立候选',balanced_replace:'替换轮廓后筛选',balanced_replace_and_add:'替换与补检后筛选' }
const observationLabels:Record<string,string> = { matches_development_reference:'已匹配对照',awaiting_independent_observation:'未匹配待复核' }
const evidenceLabels:Record<string,string> = { earlier_magnetic:'仅用较早磁图',earlier_magnetic_and_prior_srs:'较早磁图与已发布通报' }
const globalErrorLabels:Record<string,string> = { no_pixel_overlap:'三组预测均无重叠', pooled_coverage_under_75:'三组像素合起来仍不足 75%', individual_match_exists:'已有单候选符合匹配条件', only_pooled_views_cover_75:'需要跨权重合并才够覆盖', fragmented_or_candidate_excess:'轮廓太碎或范围太宽' }
const inputLabels:Record<string,string> = { local_neutral:'校正局部灰度背景',local_neutral_and_gain:'校正背景并增强局部弱信号' }
const phaseLabels:Record<string,string> = {mean:'多位置平均',median:'多位置中位数',max_agreement:'至少三个位置支持'}
const instanceGuardLabels:Record<string,string> = {replace_anchors:'保护原定位，仅替换轮廓',replace_and_supported:'轮廓替换并补入有支持的候选'}
const filterStages:Record<string,string> = {fit:'独立训练图拟合',hold:'训练留出图',development:'固定开发图'}
const seedGateNames:Record<string,string> = {retain_candidate:'按最高像素分数保留范围',rebuild_mask:'从高分像素重建范围',guarded:'重建后保护原候选'}
function seedGateName(key:string) { const [name,threshold] = key.split(':'); return `${seedGateNames[name]} · 分数线 ${threshold}` }
let timer: ReturnType<typeof setInterval> | undefined
let controller: AbortController | undefined
let detailGeneration = 0
const visible = computed(() => (data.value?.runs || []).filter(r => (category.value === 'all' || r.id.startsWith(category.value)) && (filter.value === 'all' || r.state === filter.value)))
const active = computed(() => data.value?.runs.find(r => r.state === 'running'))
const preferredRun = computed(() => active.value?.id || data.value?.progress?.last_run?.id || data.value?.runs.find(r => r.completed_epoch > 0)?.id || data.value?.runs[0]?.id || '')
function selectRun(id: string) { followCurrent.value = false; void loadDetail(id) }
function followLatest() { if (followCurrent.value && preferredRun.value) void loadDetail(preferredRun.value) }
function showCurve() { followCurrent.value = true; followLatest(); document.querySelector('.details')?.scrollIntoView({block:'start',behavior:'smooth'}) }
const points = computed(() => (detail.value?.metrics || []).map((m, i, a) => `${20+i*600/Math.max(1,a.length-1)},${160-m.validation.dice*140}`).join(' '))
function percent(n?: number) { return n == null || n < 0 ? '—' : `${(n*100).toFixed(2)}%` }
const fragments = computed(() => data.value?.ar_research?.recognition_comparison?.fragments)
const fragmentNames:Record<string,string> = {'distance:8':'仅连接短缝','prediction:24':'按模型分数连接','field:16':'加入配准磁场'}
const combined = computed(() => fragments.value?.transfer?.development.arms.with_short_fallback)
function number(n?: number) { return n == null ? '—' : n.toFixed(2) }
async function loadDetail(id: string) {
  if (selected.value !== id) detail.value = undefined
  selected.value = id
  const generation = ++detailGeneration
  try { const result = await get<Detail>('/training/run', { id }); if (generation === detailGeneration) detail.value = result }
  catch (e) { if (generation === detailGeneration) error.value = String(e) }
}
async function refresh() {
  controller?.abort(); controller = new AbortController(); loading.value = true
  try { data.value = await get<Summary>('/training/summary', undefined, { signal: controller.signal }); error.value = ''; if (data.value.available) { const id = followCurrent.value || !selected.value ? preferredRun.value : selected.value; if (id) await loadDetail(id) } }
  catch (e) { if (!(e instanceof DOMException && e.name === 'AbortError')) error.value = String(e) }
  finally { loading.value = false }
}
onMounted(() => { void refresh(); timer = setInterval(() => { void refresh() }, 10000) })
onBeforeUnmount(() => { clearInterval(timer); controller?.abort(); detailGeneration++ })
</script>

<template>
  <div class="training">
    <header><div><h1>本地模型实验</h1><p>{{ data?.experiment || '实验协议' }} · 使用 Conda mdva311 · 单 GPU 顺序运行 · 每 10 秒读取本地真实进度</p></div><div class="header-actions"><button v-if="preferredRun" @click="showCurve">查看当前或最近训练曲线</button><button :disabled="loading" @click="refresh">{{ loading ? '读取中…' : '刷新进度' }}</button></div></header>
    <p v-if="error" class="error" role="alert">读取失败：{{ error }}。已有结果仍保留，可点击刷新重试。</p>
    <section v-if="data?.ar_research" class="details" aria-label="AR 活动区研究进度">
      <h2>AR 活动区研究</h2>
      <section v-if="fragments" aria-label="局部碎片合并复验">
        <h3>局部碎片合并复验</h3>
        <p v-if="combined"><strong>276 张开发图 · 查准率 {{ percent(combined.score.reference_precision) }} · 检出率 {{ percent(combined.score.recall) }}</strong>。在原先已匹配的 {{ fragments.baseline.matched }} 处基础上，找回 {{ combined.gained }} 处，丢失 {{ combined.lost }} 处。未匹配候选从 {{ fragments.baseline.unmatched }} 个降到 {{ combined.score.unmatched }} 个。</p>
        <p v-if="fragments.replication.state">跨种子复验 · {{ ({training:'训练中',evaluating:'逐图核对中',completed:'已完成',failed:'运行失败',paused:'已暂停',needs_verification:'进程待核对'} as Record<string,string>)[fragments.replication.state] || fragments.replication.state }}<span v-if="fragments.replication.seed"> · 种子 {{ fragments.replication.seed }}</span><span v-if="fragments.replication.total"> · {{ fragments.replication.processed }} / {{ fragments.replication.total }} 张</span></p>
        <p v-if="fragments.replication.error" class="error">{{ fragments.replication.error }}</p>
        <p v-for="(item,seed) in fragments.replicas" :key="seed">种子 {{ seed }} · 匹配 {{ item.score.matched }} 处 · 找回 {{ item.gained }} 处 · 丢失 {{ item.lost }} 处 · 未匹配 {{ item.score.unmatched }} 个 · {{ item.passes_paired_gate && item.passes_original_gate ? '通过复验门槛' : '未通过复验门槛' }}</p>
        <p v-if="fragments.stability">三个微调种子都找到 {{ fragments.stability.groups.all.every_seed }} 处，都漏掉 {{ fragments.stability.groups.all.never_matched }} 处。最小面积组有 {{ fragments.stability.groups.small.never_matched }} 处在三次运行中都未匹配。</p>
        <details v-if="fragments.reference_review || fragments.review_trajectory || fragments.fresh_reference_review || fragments.compact_reference_review">
          <summary>新观测边界复核</summary>
          <template v-if="fragments.fresh_reference_review">
            <p v-if="fragments.fresh_reference_review.status.state==='collecting'">2026 年新日期采集 · 已核对 {{ fragments.fresh_reference_review.status.processed }} / {{ fragments.fresh_reference_review.status.total }} 个候选编号。</p>
            <p v-if="fragments.fresh_reference_review.status.state==='needs_verification'">采集进程状态待核对。已保存资料可从报告查看。</p>
            <template v-if="fragments.fresh_reference_review.result">
              <p>2026 年新日期 · {{ fragments.fresh_reference_review.result.frames }} 张实测磁图，覆盖 {{ fragments.fresh_reference_review.result.groups }} 个候选编号。物理初筛找到 {{ fragments.fresh_reference_review.result.weak_small_frames }} 张弱场小区域和 {{ fragments.fresh_reference_review.result.weak_limb_frames }} 张弱场近边缘区域。正式独立审核 {{ fragments.fresh_reference_review.result.approved_training_references }} 张。</p>
              <p v-if="fragments.fresh_reference_review.result.frames"><a href="/api/training/reference-review/fresh/index.html" target="_blank" rel="noopener">打开 2026 年新增观测</a></p>
            </template>
          </template>
          <template v-if="fragments.compact_reference_review">
            <p v-if="fragments.compact_reference_review.status.state==='collecting'">紧凑弱磁核双时刻核查 · {{ fragments.compact_reference_review.status.processed }} / {{ fragments.compact_reference_review.status.total }} 个编号。</p>
            <p v-if="fragments.compact_reference_review.status.state==='needs_verification'">双时刻核查进程待核对。</p>
            <template v-if="fragments.compact_reference_review.result">
              <p>{{ fragments.compact_reference_review.result.groups }} 个候选在两次实测中显示紧凑弱磁核，共 {{ fragments.compact_reference_review.result.frames }} 张磁图。磁核提供定位线索，完整活动区范围需要核对。</p>
              <p v-if="fragments.compact_reference_review.result.frames"><a href="/api/training/reference-review/compact/index.html" target="_blank" rel="noopener">查看双时刻弱磁核候选</a></p>
            </template>
          </template>
          <p v-if="fragments.unlabelled_core_probe">输入排查 · {{ fragments.unlabelled_core_probe.images }} 张实测图中，线性映射有 {{ fragments.unlabelled_core_probe.rates.linear_500.single_candidate_covers_most || 0 }} 张的单个候选覆盖至少 75% 的磁核，弱场对比增强映射有 {{ fragments.unlabelled_core_probe.rates.asinh_review.single_candidate_covers_most || 0 }} 张。区域查准率和检出率待独立完整轮廓确认。</p>
          <p v-if="fragments.reference_review">{{ fragments.reference_review.frames }} 张实测磁图、{{ fragments.reference_review.groups }} 个候选编号，{{ fragments.reference_review.priority_frames }} 张优先。已通过独立边界审核 {{ fragments.reference_review.approved_training_references }} 张。</p>
          <p v-if="fragments.reference_review"><a href="/api/training/reference-review/index.html" target="_blank" rel="noopener">打开边界复核工作区</a></p>
          <p v-if="fragments.review_trajectory">开发集 {{ fragments.review_trajectory.frames }} 张待核对图，涉及 {{ fragments.review_trajectory.numbered_groups }} 个通报短编号。已复算 {{ fragments.review_trajectory.adjacent_projection_pairs }} 对相邻观测。</p>
          <p v-if="fragments.review_trajectory"><a href="/api/training/reference-review/trajectory.html" target="_blank" rel="noopener">查看逐日磁图与投影结果</a></p>
        </details>
        <p v-if="fragments.physical_growth_ready"><a href="/api/training/reference-review/physical-growth/index.html" target="_blank" rel="noopener">查看 1 月 29 日活动区核验、轮廓扩展对照与 163 项自动核验</a></p>
        <details v-if="fragments.candidate_consensus" data-testid="ar-candidate-consensus">
          <summary>活动区候选复核 · {{ fragments.candidate_consensus.review.candidates }} 项</summary>
          <p>涉及 {{ fragments.candidate_consensus.review.images }} 张固定开发图。通报、跨时磁图和模型轮廓提供复核线索。</p>
          <p v-if="fragments.candidate_gallery_ready"><a href="/api/training/reference-review/candidate-audit/index.html" target="_blank" rel="noopener">按日期和证据查看候选</a></p>
          <ul><li v-for="(label, key) in candidateReviewGroups" :key="key">{{ label }} · {{ fragments.candidate_consensus.review.priority[key] ?? 0 }} 项</li></ul>
          <details v-if="fragments.hourly_review" data-testid="ar-hourly-review">
            <summary>相邻时刻实测磁场核对</summary>
            <p>将前后各一小时的实测磁图投影到同一网格。结果用于核对磁结构能否复现，区域归属与轮廓仍需复核。</p>
            <ul><li v-for="(row, key) in fragments.hourly_review.groups" :key="key">{{ hourlyLabels[key] || key }} · {{ row.planned_cases }} 项，前后均可测 {{ row.cases_with_two_measured_frames }} 项，通过双侧一致性筛查 {{ row.two_sided_supported }} 项。</li></ul>
            <p v-if="fragments.hourly_bulletin">当时已发布的 NOAA 通报中，{{ fragments.hourly_bulletin.groups.review?.one_nearby_position ?? 0 }} 项优先候选各有一个邻近编号。旧归组丢失原匹配的案例中，{{ fragments.hourly_bulletin.groups.lost?.distinct_positions ?? 0 }} 项有两个可分别对应的通报编号。</p>
            <p v-if="fragments.sharp_split_identity">归档 SHARP 跟踪区域 · 核对 {{ fragments.sharp_split_identity.records }} 项。旧错并中有 {{ fragments.sharp_split_identity.groups.lost?.separate_tracks ?? 0 }} 项分别覆盖两个不同跟踪区域。相关资料用于事后复核。</p>
            <template v-for="(guard, phase) in {hold:fragments.sharp_guard_hold, development:fragments.sharp_guard_development}" :key="phase">
              <p v-if="guard">同一 SHARP 跟踪区域支持时才归组 · {{ phase==='hold' ? '训练留出' : '固定开发集' }} {{ guard.images }} 张 · 找回 {{ guard.gained }} 处，丢失 {{ guard.lost }} 处。未匹配候选 {{ guard.baseline.unmatched }} → {{ guard.result.unmatched }}。{{ guard.passed ? '达到本阶段门槛' : '未达到本阶段门槛' }}。</p>
            </template>
            <details v-if="fragments.compact_hold?.state === 'completed'">
              <summary>小活动区补检 · 96 图训练留出</summary>
              <p>按匹配／漏检／未匹配候选计，基线为 154／56／81，紧凑 SHARP 轮廓为 155／55／82，加入观测前 NOAA 位置约束后为 154／56／81。两臂均未达到推进门槛。</p>
              <p>32 图有磁图配准，21 图有通过配准的归档轮廓。新增两个候选，找回一处完全漏检，已有匹配损失为零。实时可用性尚未验证。</p>
            </details>
            <details v-if="fragments.sharp_neighbor_joins" data-testid="ar-sharp-neighbor-joins">
              <summary>补充归组 · 只用同一个单编号跟踪区域</summary>
              <template v-for="(item, phase) in {hold:fragments.sharp_neighbor_joins.hold, development:fragments.sharp_neighbor_joins.development}" :key="phase">
                <p v-if="item">{{ phase==='hold' ? '训练留出' : '固定开发集' }} {{ item.images }} 张 · 检查 {{ item.proposed }} 对新提议，归组 {{ item.joins }} 对。相对原 SHARP 方案找回 {{ item.gained }} 处，丢失 {{ item.lost }} 处，未匹配候选 {{ item.guarded.unmatched }} → {{ item.result.unmatched }} 个。</p>
              </template>
              <p v-if="!fragments.sharp_neighbor_joins.development">留出组未支持继续，固定开发集沿用上一轮评价。</p>
              <template v-else>
                <p>开发集区域查准率 {{ percent(fragments.sharp_neighbor_joins.development.result.reference_precision) }}，检出率 {{ percent(fragments.sharp_neighbor_joins.development.result.recall) }}。</p>
                <p v-if="!fragments.sharp_neighbor_joins.development.passes_vs_guarded">本轮相对上一轮 SHARP 方案的改善未达到推进门槛，继续使用已冻结的应用权重。</p>
              </template>
              <p v-if="fragments.sharp_neighbor_gallery_ready"><a href="/api/training/reference-review/sharp-neighbor/index.html" target="_blank" rel="noopener">查看全部补充归组案例</a></p>
            </details>
            <p><a href="/api/training/reference-review/hourly/index.html" target="_blank" rel="noopener">打开实测磁图对照</a></p>
          </details>
          <template v-for="(evaluation, phase) in {hold:fragments.candidate_consensus.hold, transfer:fragments.split_transfer?.transfer, development:fragments.split_transfer?.development}" :key="phase">
            <template v-if="evaluation">
              <h4>{{ phase==='hold' ? '原训练留出' : phase==='transfer' ? '额外训练迁移复验' : '固定开发集探索' }} · {{ evaluation.images }} 张</h4>
              <p>冻结基准 {{ evaluation.baseline.matched }} 处匹配、{{ evaluation.baseline.unmatched }} 个未匹配候选。</p>
              <div class="table"><table>
                <thead><tr><th>归组方法</th><th>归组</th><th>找回</th><th>丢失</th><th>未匹配候选</th></tr></thead>
                <tbody><tr v-for="(trial, name) in evaluation.arms" :key="name"><td>{{ consensusArms[name] || name }}</td><td>{{ trial.joins }}</td><td>{{ trial.gained }}</td><td>{{ trial.lost }}</td><td>{{ trial.score.unmatched }}</td></tr></tbody>
              </table></div>
            </template>
          </template>
        </details>
        <details v-if="fragments.native_proposal" data-testid="ar-native-proposal">
          <summary>小活动区独立补检 · {{ nativeArStates[fragments.native_proposal.status.state ?? ''] || '待运行' }}</summary>
          <p>两组共用 {{ fragments.native_proposal.fit_images }} 张训练图，使用同一批局部图块。每组 {{ fragments.native_proposal.epochs }} 轮、{{ fragments.native_proposal.updates }} 次更新。只加入与原候选互不接触的连续小区域。</p>
          <p v-if="fragments.native_proposal.status.state==='running' && fragments.native_proposal.status.phase==='training'">{{ nativeArArms[fragments.native_proposal.status.arm ?? ''] }} · 已保存 {{ fragments.native_proposal.status.completed_epoch }} 轮 · 第 {{ fragments.native_proposal.status.epoch }} 轮，第 {{ fragments.native_proposal.status.step }}／{{ fragments.native_proposal.status.steps }} 批</p>
          <p v-else-if="fragments.native_proposal.status.state==='running'">{{ fragments.native_proposal.status.phase==='hold' ? '训练留出逐图复算' : '固定开发集逐图复算' }} · {{ fragments.native_proposal.status.processed }}／{{ fragments.native_proposal.status.total }} 张</p>
          <p v-if="fragments.native_proposal.status.error" class="error">{{ fragments.native_proposal.status.error }}</p>
          <template v-if="fragments.native_proposal.result">
            <template v-for="(evaluation, phase) in {hold:fragments.native_proposal.result.hold, development:fragments.native_proposal.result.development}" :key="phase">
              <template v-if="evaluation">
                <h4>{{ phase==='hold' ? '训练留出' : '固定开发集' }} · {{ evaluation.images }} 张</h4>
                <p>冻结基准 {{ evaluation.baseline.matched }} 处匹配、{{ evaluation.baseline.unmatched_references }} 处漏检、{{ evaluation.baseline.unmatched }} 个未匹配候选。</p>
                <div class="table"><table>
                  <thead><tr><th>方案及阈值</th><th>新增候选</th><th>找回</th><th>其中小区域</th><th>其中原先零重叠</th><th>丢失</th><th>未匹配候选</th><th>推进</th></tr></thead>
                  <tbody><tr v-for="(row, name) in evaluation.trials" :key="name"><td>{{ nativeArArms[name.split(':')[0]] || name }} · {{ name.split(':')[1] }}</td><td>{{ row.added }}</td><td>{{ row.gained }}</td><td>{{ row.tiny_gained }}</td><td>{{ row.zero_overlap_gained }}</td><td>{{ row.lost }}</td><td>{{ row.score.unmatched }}</td><td>{{ row.eligible ? '通过' : '未通过' }}</td></tr></tbody>
                </table></div>
              </template>
            </template>
            <p v-if="!fragments.native_proposal.result.development">留出结果未达推进门槛，固定开发集继续沿用已有结果。</p>
          </template>
        </details>
        <details v-if="fragments.supported_split" data-testid="ar-supported-split">
          <summary>试验 · 按分开的轮廓拆分候选</summary>
          <p>{{ fragments.supported_split.hold.images }} 张训练留出图。冻结基准匹配 {{ fragments.supported_split.hold.baseline.matched }} 处，未匹配候选 {{ fragments.supported_split.hold.baseline.unmatched }} 个。</p>
          <ul><li v-for="(row, key) in fragments.supported_split.hold.arms" :key="key">{{ supportedSplitLabels[key] || key }} · 拆分 {{ row.splits }} 处，找回 {{ row.gained }} 处，丢失 {{ row.lost }} 处，未匹配候选 {{ row.score.unmatched }} 个。</li></ul>
          <p v-if="!fragments.supported_split.selected.length">两种规则均未通过推进门槛，保留冻结候选。</p>
          <p v-if="fragments.split_gallery_ready"><a href="/api/training/reference-review/split-review/index.html" target="_blank" rel="noopener">查看全部匹配变化案例</a></p>
        </details>
        <details v-if="fragments.persistent_coverage || fragments.polarity_replay">
          <summary>反复漏检、训练样本与亮暗对照</summary>
          <p v-if="fragments.persistent_coverage">{{ fragments.persistent_coverage.repeated_misses.zero_overlap }} 处参考区域与原预测完全无重叠。在可测的 {{ fragments.persistent_coverage.repeated_misses.zero_overlap_measured }} 处中，{{ fragments.persistent_coverage.repeated_misses.zero_overlap_weak }} 处达到本轮弱场筛查条件（区域内磁场绝对值的第 95 百分位不超过 200 G）。</p>
          <p v-if="fragments.persistent_coverage">{{ fragments.persistent_coverage.training.fine_tune.images }} 张实际微调图中，已测弱场小区域 {{ fragments.persistent_coverage.training.fine_tune.targets.weak_measured_small.regions }} 处，已测弱场近边缘区域 {{ fragments.persistent_coverage.training.fine_tune.targets.weak_measured_near_limb.regions }} 处。未配准磁图无法计入弱场数量。</p>
          <p v-if="fragments.persistent_coverage?.training.outside_fine_tune_and_hold_groups">排除与训练或留出共享日期、活动区编号的组后，还有 {{ fragments.persistent_coverage.training.outside_fine_tune_and_hold_groups.images }} 张原训练图，已测弱场小区域 {{ fragments.persistent_coverage.training.outside_fine_tune_and_hold_groups.targets.weak_measured_small.regions }} 处。</p>
          <p v-if="fragments.polarity_replay?.development">固定开发磁图仅在日面内对调亮暗。对调图多找到 {{ fragments.polarity_replay.development.arms.reverse_only.gained }} 处，失去原有 {{ fragments.polarity_replay.development.arms.reverse_only.lost }} 处。这个对照用于检查模型对图像表达的敏感程度。</p>
          <details v-if="fragments.fits_boundary_replay" data-testid="ar-fits-boundary-replay">
            <summary>实测磁图 · 输入映射对完整区域的影响</summary>
            <p>固定开发集 {{ fragments.fits_boundary_replay.development.images }} 张，其中 {{ fragments.fits_boundary_replay.development.paired.images }} 张有合格的同刻配准磁图。下表比较这些图像上的同一套权重和人工区域。每处匹配要求候选覆盖参考区域至少 75%，且候选自身至少 50% 落在参考区域内。</p>
            <div class="table"><table>
              <thead><tr><th>输入</th><th>区域查准率</th><th>区域检出率</th><th>匹配</th><th>找回／丢失</th><th>未匹配候选</th></tr></thead>
              <tbody>
                <tr><td>源数据磁图</td><td>{{ percent(fragments.fits_boundary_replay.development.paired.baseline.reference_precision) }}</td><td>{{ percent(fragments.fits_boundary_replay.development.paired.baseline.recall) }}</td><td>{{ fragments.fits_boundary_replay.development.paired.baseline.matched }}</td><td>基准</td><td>{{ fragments.fits_boundary_replay.development.paired.baseline.unmatched }}</td></tr>
                <tr v-for="(row, name) in fragments.fits_boundary_replay.development.paired.arms" :key="name"><td>{{ fieldMappings[name] || name }}</td><td>{{ percent(row.score.reference_precision) }}</td><td>{{ percent(row.score.recall) }}</td><td>{{ row.score.matched }}</td><td>{{ row.gained }}／{{ row.lost }}</td><td>{{ row.score.unmatched }}</td></tr>
              </tbody>
            </table></div>
            <ul><li v-for="(row, name) in fragments.fits_boundary_replay.development.strata" :key="name">{{ fieldGroups[name] || name }} · {{ row.references }} 处，源磁图匹配 {{ row.baseline }} 处，线性映射 {{ row.linear_500 }} 处，弱场增强 {{ row.asinh_review }} 处。</li></ul>
            <p v-if="!fragments.fits_boundary_replay.growth_passed_hold">保护性扩展仅在 {{ fragments.fits_boundary_replay.hold.paired.images }} 张已配准的训练留出图上评价，未通过推进门槛。</p>
          </details>
          <template v-if="fragments.polarity_training">
            <p>亮暗交替训练 · {{ ({training:'训练中',evaluating:'逐图核对中',completed:'已完成',failed:'运行失败',paused:'已暂停',needs_verification:'进程待核对'} as Record<string,string>)[fragments.polarity_training.status.state] || fragments.polarity_training.status.state }} · 已保存 {{ fragments.polarity_training.run?.completed_epoch ?? 0 }} / 4 轮<span v-if="fragments.polarity_training.status.total"> · 复算 {{ fragments.polarity_training.status.processed }} / {{ fragments.polarity_training.status.total }} 张</span></p>
            <p v-if="fragments.polarity_training.status.error" class="error">{{ fragments.polarity_training.status.error }}</p>
            <template v-for="(item,part) in fragments.polarity_training.result?.results" :key="part">
              <p>{{ part==='hold' ? '训练留出' : '固定开发图' }} · 原图找回 {{ item.gained }} 处、丢失 {{ item.lost }} 处 · 未匹配候选 {{ item.scores.native.unmatched }} 个 · {{ item.eligible ? '通过本阶段门槛' : '未通过本阶段门槛' }}。</p>
              <p>只在一种亮暗表达下识别成功的区域 · 原规则 {{ (item.baseline_native_only_matches ?? 0)+(item.baseline_reversed_only_matches ?? 0) }} 处 · 配对训练后 {{ item.native_only_matches+item.reversed_only_matches }} 处。</p>
            </template>
          </template>
        </details>
        <details v-if="fragments.novel_noaa?.cohort">
          <summary>补充弱场难例的等预算训练</summary>
          <p>老训练集内找到 {{ fragments.novel_noaa.cohort.new_hard_noaa }} 个此前微调未见过的弱场活动区编号。两组分别替换 {{ fragments.novel_noaa.cohort.replacements }} 张图，每组仍用 {{ fragments.novel_noaa.cohort.training_images_per_arm }} 张图。</p>
          <p v-for="(run,key) in fragments.novel_noaa.runs" :key="key">{{ key==='targeted' ? '增加弱场难例' : '配对普通样本' }} · 已保存 {{ run?.completed_epoch ?? 0 }} / 4 轮<span v-if="fragments.novel_noaa.status.state==='training' && fragments.novel_noaa.status.arm===key"> · 训练中</span></p>
          <p v-if="fragments.novel_noaa.status.error" class="error">{{ fragments.novel_noaa.status.error }}</p>
          <p v-if="fragments.novel_noaa.status.total">已复算 {{ fragments.novel_noaa.status.processed }} / {{ fragments.novel_noaa.status.total }} 张</p>
          <template v-for="(item,part) in fragments.novel_noaa.result?.results" :key="part">
            <p>{{ part==='hold' ? '训练留出' : '固定开发图' }} · 冻结候选匹配 {{ item.versus_frozen.baseline.matched }} 处 · 普通样本匹配 {{ item.versus_control.baseline.matched }} 处 · 弱场难例组匹配 {{ item.versus_frozen.score.matched }} 处。相对冻结候选，找回 {{ item.versus_frozen.gained }} 处、丢失 {{ item.versus_frozen.lost }} 处、未匹配候选 {{ item.versus_frozen.score.unmatched }} 个。{{ item.eligible ? '通过本阶段门槛' : '未通过本阶段门槛' }}。</p>
          </template>
        </details>
        <template v-if="fragments.piece_training">
          <p>逐磁斑覆盖训练 · {{ ({preparing:'核验训练数据',training:'训练中',evaluating:'逐图核对中',completed:'已完成',failed:'运行失败',paused:'已暂停',needs_verification:'进程待核对'} as Record<string,string>)[fragments.piece_training.status.state] || fragments.piece_training.status.state }} · 已保存 {{ fragments.piece_training.run?.completed_epoch ?? 0 }} / 4 轮<span v-if="fragments.piece_training.status.total"> · 复算 {{ fragments.piece_training.status.processed }} / {{ fragments.piece_training.status.total }} 张</span></p>
          <p v-if="fragments.piece_training.status.error" class="error">{{ fragments.piece_training.status.error }}</p>
          <p v-for="(item,part) in fragments.piece_training.result?.results" :key="part">{{ part==='hold' ? '训练留出' : '固定开发图' }} · 找回 {{ item.gained }} 处 · 丢失 {{ item.lost }} 处 · 未匹配候选 {{ item.score.unmatched }} 个 · {{ item.eligible ? '通过本阶段门槛' : '未通过本阶段门槛' }}。</p>
          <p v-if="fragments.piece_training.checkpoint_review">留出图检查 · 第 {{ fragments.piece_training.checkpoint_review.best_dice_epoch }} 轮的 Dice 最高，但找回 {{ fragments.piece_training.checkpoint_review.best_dice_on_hold.gained }} 处、丢失 {{ fragments.piece_training.checkpoint_review.best_dice_on_hold.lost }} 处。与第 4 轮共同找回 {{ fragments.piece_training.checkpoint_review.shared_recoveries }} 处。</p>
        </template>
        <details v-if="fragments.grouping">
          <summary>分离图块归组与错并复核</summary>
          <p>归组给分离图块分配同一活动区编号，保留原有像素和间隙。以下为固定开发图结果。</p>
          <template v-for="(arm,key) in fragments.grouping" :key="key">
            <p v-if="arm.development">{{ key==='recover_only' ? '按能否找回训练' : '按同区归属和保护原结果训练' }} · 找回 {{ arm.development.gained }} 处 · 丢失 {{ arm.development.lost }} 处 · 未匹配候选 {{ arm.development.score.unmatched }} 个 · {{ arm.passes_gate ? '通过推进门槛' : '未通过推进门槛' }}。</p>
          </template>
          <p v-if="fragments.grouping_capacity">用人工范围辅助核对，即使每次都选对组合，同时保护已匹配结果，现有图块最多能找回 {{ fragments.grouping_capacity.rules.up_to_four.recovered }} 处。该数字用于判断现有像素还剩多少改进空间。</p>
          <figure v-for="item in fragments.grouping_cases" :key="item.asset">
            <figcaption>{{ item.outcome==='lost' ? '失去原匹配' : '找回原漏检' }} · {{ item.date }} UTC · 图内区域 {{ item.reference }} · 覆盖参考 {{ percent(item.after_reference_coverage) }} · 候选落在参考内 {{ percent(item.after_candidate_coverage) }}</figcaption>
            <img loading="lazy" style="max-width:100%;height:auto" :src="'/api/training/fragment-image?collection=grouping&amp;id='+item.asset.slice(-7,-4)" alt="原磁图、人工范围、归组前和归组后的四栏对照">
          </figure>
        </details>
        <template v-if="fragments.domain_trial">
          <p>训练与推理灰度一致性对照 · {{ ({preparing:'核验训练数据',training:'训练中',evaluating:'逐图核对中',completed:'已完成',failed:'运行失败',paused:'已暂停',needs_verification:'进程待核对'} as Record<string,string>)[fragments.domain_trial.status.state] || fragments.domain_trial.status.state }} · 已保存 {{ fragments.domain_trial.epoch }} / 4 轮</p>
          <p v-if="fragments.domain_trial.status.error" class="error">{{ fragments.domain_trial.status.error }}</p>
          <p v-for="(item,part) in fragments.domain_trial.result?.results" :key="part">{{ part==='hold' ? '训练留出' : '固定开发图' }} · 找回 {{ item.gained }} 处 · 丢失 {{ item.lost }} 处 · 未匹配候选从 {{ item.baseline.unmatched }} 个变为 {{ item.score.unmatched }} 个。</p>
        </template>
        <details v-if="fragments.human_workbench" data-testid="ar-human-workbench">
            <summary>活动区标注试用 · {{ fragments.human_workbench.cases }} 张</summary>
            <p>同一批图各做一次纯人工与候选修订，使用相同工具。浏览器记录实际耗时与最终掩膜。已核验的人工配对 {{ fragments.human_workbench.verified_human_pairs }}／{{ fragments.human_workbench.cases }}。</p>
            <p><a href="/api/training/reference-review/trial/index.html" target="_blank" rel="noopener">打开标注计时试用</a></p>
        </details>
        <details><summary>查看方法对照与真实图像</summary>
          <p v-if="fragments.native">冻结的研究候选已导出并逐图回读 {{ fragments.native.images }} 张原尺寸标注掩膜。独立盲测待完成。</p>
          <p v-if="fragments.residuals">漏检拆解 · 完全没有预测像素 {{ fragments.residuals.misses.no_predicted_pixels }} 处 · 合计覆盖不足 {{ fragments.residuals.misses.combined_coverage_under_75 }} 处 · 碎片分散 {{ fragments.residuals.misses.fragmented_across_candidates }} 处 · 范围过宽 {{ fragments.residuals.misses.candidate_coverage_under_50 }} 处。</p>
          <template v-if="fragments.previous_day">
            <p>前一天的磁图可配准核对 {{ fragments.previous_day.availability.evaluated || 0 }} 张。其余图像沿用单图结果。</p>
            <p v-for="(item,name) in fragments.previous_day.arms" :key="name">{{ name==='projection' ? '按太阳自转投影' : '投影并核对当天磁场' }} · 新增 {{ item.added }} 个候选 · 找回 {{ item.gained }} 处 · 丢失 {{ item.lost }} 处 · 全组未匹配候选 {{ item.score.unmatched }} 个。</p>
          </template>
          <p v-for="(item,name) in fragments.development" :key="name">{{ fragmentNames[name] }} · 匹配 {{ item.score.matched }} 处 · 丢失 {{ item.lost }} 处 · 未匹配 {{ item.score.unmatched }} 个</p>
          <p v-if="fragments.transfer">另有 {{ fragments.transfer.transfer.images }} 张训练来源图，用于核对既定规则。未匹配候选从 {{ fragments.transfer.transfer.baseline.unmatched }} 个降到 {{ fragments.transfer.transfer.arms.with_short_fallback.score.unmatched }} 个。新盲测待验收。</p>
          <p>每张局部图从左到右依次为磁图、连接前、连接后。绿色标出对应人工区域，橙色标出模型预测。</p>
          <p v-if="fragments.split_trial">将双核心候选沿细颈切开，在训练留出找回 {{ fragments.split_trial.hold.gained }} 处、丢失 {{ fragments.split_trial.hold.lost }} 处。</p>
          <template v-if="fragments.acceptance_cases?.length">
            <figure v-for="item in fragments.acceptance_cases" :key="item.asset">
              <figcaption>{{ item.reason }} · {{ item.date }} UTC · 图内区域 {{ item.reference }}</figcaption>
              <img loading="lazy" style="max-width:100%;height:auto" :src="'/api/training/fragment-image?collection=acceptance&amp;id='+item.asset.slice(-7,-4)" alt="活动区原始磁图及合并前后轮廓">
            </figure>
          </template>
          <figure v-for="item in (fragments.acceptance_cases?.length ? [] : fragments.cases)" :key="item.asset">
            <figcaption>{{ item.date }} · {{ fragmentNames[item.rule] }} · {{ item.event==='gained' ? '找回' : '丢失' }}区域 {{ item.reference }}</figcaption>
            <img loading="lazy" style="max-width:100%;height:auto" :src="'/api/training/fragment-image?id='+item.asset.slice(-7,-4)" alt="活动区磁图及连接前后对照">
          </figure>
        </details>
      </section>
      <p v-if="data.ar_research.extent"><strong>范围补全候选 · {{ data.ar_research.extent.replications }} 组权重通过开发推进门槛</strong>。现用权重配合范围补全，在开发集匹配 {{ data.ar_research.extent.score.matched }} 处，查准率 {{ percent(data.ar_research.extent.score.reference_precision) }}，检出率 {{ percent(data.ar_research.extent.score.recall) }}。待独立盲测。</p>
      <details v-if="data.ar_research.weak_field" class="details">
        <summary>AR 漏检磁场对照</summary>
        <p>{{ data.ar_research.weak_field.misses }} 处完全漏检中，{{ data.ar_research.weak_field.measured }} 处可测量磁场。{{ data.ar_research.weak_field.surround.measured }} 处有足够的周围背景读数，其中 {{ data.ar_research.weak_field.surround.gain_at_least_50_gauss }} 处的强磁场读数较周围高至少 50 G。此值用于对照磁场强弱。</p>
        <div v-if="Object.keys(data.ar_research.weak_field.trials).length" class="table">
          <table><thead><tr><th>方案</th><th>匹配</th><th>找回原先完全漏检</th><th>丢失原匹配</th><th>未匹配候选</th><th>推进门槛</th></tr></thead><tbody>
            <tr v-for="(trial,key) in data.ar_research.weak_field.trials" :key="key"><td>{{ arTrials[key] }}</td><td>{{ trial.score.matched }}</td><td>{{ trial.recovered_no_overlap }}</td><td>{{ trial.lost }}</td><td>{{ trial.score.unmatched }}</td><td>{{ trial.passes_gate ? '通过' : '未通过' }}</td></tr>
          </tbody></table>
        </div>
        <p v-for="trial in data.ar_research.weak_field.replications" :key="trial.seed">{{ trial.seed }} 复验 · 匹配 {{ trial.score.matched }} 处 · 丢失原匹配 {{ trial.lost }} 处 · 未匹配候选 {{ trial.score.unmatched }} 个 · {{ trial.passes_gate ? '通过开发推进门槛' : '未通过开发推进门槛' }}</p>
        <p v-if="data.ar_research.weak_field.quiet">{{ data.ar_research.weak_field.quiet.images }} 张历史宁静期筛查图中，出现候选的图从 {{ data.ar_research.weak_field.quiet.baseline }} 张变为 {{ data.ar_research.weak_field.quiet.enhanced }} 张。独立无目标图像的误报率待验收。</p>
      </details>
      <details v-if="data.ar_research.dual_view" class="details">
        <summary>AR 原图与增强图的候选对照</summary>
        <p>{{ labels[data.ar_research.dual_view.status.state] || data.ar_research.dual_view.status.state }}<span v-if="data.ar_research.dual_view.status.stage"> · {{ dualStages[data.ar_research.dual_view.status.stage] }} · {{ data.ar_research.dual_view.status.evaluated }} / {{ data.ar_research.dual_view.status.total }} 张</span></p>
        <p v-if="data.ar_research.dual_view.status.error" class="error">{{ data.ar_research.dual_view.status.error }}</p>
        <div v-if="data.ar_research.dual_view.results" class="table">
          <table><thead><tr><th>方案</th><th>自动匹配</th><th>找回</th><th>丢失原匹配</th><th>自动未匹配</th><th>分流复核</th><th>未匹配与复核合计</th><th>自动候选推进门槛</th></tr></thead><tbody>
            <tr v-for="(trial,key) in data.ar_research.dual_view.results" :key="key"><td>{{ dualTrials[key] }}</td><td>{{ trial.score.matched }}</td><td>{{ trial.gained }}</td><td>{{ trial.lost }}</td><td>{{ trial.score.unmatched }}</td><td>{{ trial.review_candidates }}</td><td>{{ trial.unmatched_plus_review }}</td><td>{{ trial.passes_automatic_gate ? '通过' : '未通过' }}</td></tr>
          </tbody></table>
        </div>
        <p v-if="data.ar_research.dual_view.baseline">增强图基线匹配 {{ data.ar_research.dual_view.baseline.matched }} 处，未匹配候选 {{ data.ar_research.dual_view.baseline.unmatched }} 个。分流数计入人工复核工作量。</p>
        <p v-for="(growth,key) in data.ar_research.dual_view.growth" :key="key">{{ dualTrials[key] }} · 匹配 {{ growth.score.matched }} 处 · 找回 {{ growth.gained }} 处 · 丢失 {{ growth.lost }} 处 · {{ growth.passes_gate ? '通过开发推进门槛' : '未通过开发推进门槛' }}</p>
        <template v-if="data.ar_research.dual_view.quiet">
          <p>历史宁静期筛查 · {{ data.ar_research.dual_view.quiet_images }} 张图 · 独立无目标误报率待验收</p>
          <p v-for="(screen,key) in data.ar_research.dual_view.quiet" :key="key">{{ dualTrials[key] }} · {{ screen.images_with_automatic }} 张有自动候选，{{ screen.images_with_review }} 张需要复核</p>
        </template>
      </details>
      <details v-if="data.ar_research.weak_train" class="details">
        <summary>AR 弱对比训练对照</summary>
        <p v-for="arm in data.ar_research.weak_train.arms" :key="arm.label">{{ arm.label }} · {{ labels[arm.status.state] || arm.status.state }} · 已保存 {{ arm.status.completed_epoch }} / {{ data.ar_research.weak_train.epochs }} 轮<span v-if="arm.score"> · 匹配 {{ arm.score.matched }} 处 · 漏检 {{ arm.score.unmatched_references }} 处 · 未匹配候选 {{ arm.score.unmatched }} 个</span><span v-if="arm.quiet_images"> · 历史宁静筛查 {{ arm.quiet_candidate_images }} / {{ arm.quiet_images }} 张出现候选</span></p>
        <p v-if="data.ar_research.weak_train.progress.error" class="error" role="alert">{{ data.ar_research.weak_train.progress.error }}</p>
        <p v-if="data.ar_research.weak_train.comparison.state === 'completed'">相对冻结基线{{ data.ar_research.weak_train.comparison.passes_vs_frozen ? '通过' : '未通过' }}，相对同预算对照{{ data.ar_research.weak_train.comparison.passes_vs_control ? '通过' : '未通过' }}。独立盲测待验收。</p>
      </details>
      <details v-if="data.ar_research.local_roi" class="details">
        <summary>AR 局部轮廓模型对照</summary>
        <p>局部训练样本 {{ data.ar_research.local_roi.corpus.fit?.crops }} 个，训练内部核验样本 {{ data.ar_research.local_roi.corpus.hold?.crops }} 个。</p>
        <p v-for="(run,key) in data.ar_research.local_roi.training" :key="key">{{ roiLabels[key] }} · 已保存 {{ run.epochs }} 轮 · {{ run.steps }} 次优化</p>
        <p v-for="(result,key) in data.ar_research.local_roi.results" :key="key">{{ roiLabels[key] }} · 整图开发集匹配 {{ result.score.matched }} 处 · 找回 {{ result.gained }} 处 · 丢失 {{ result.lost }} 处 · 历史宁静筛查 {{ result.quiet_candidate_images }} / {{ data.ar_research.local_roi.quiet_images }} · {{ result.passes_gate ? '通过开发推进门槛' : '未通过开发推进门槛' }}</p>
      </details>
      <details v-if="data.ar_research.recognition_comparison" class="details">
        <summary>AR 识别对照与逐活动区训练</summary>
        <template v-if="data.ar_research.recognition_comparison.field_evidence">
          <h3>候选磁场证据与人工复核</h3>
          <p v-if="data.ar_research.recognition_comparison.field_evidence.status.state === 'running'">正在采集候选磁场证据 · {{ filterStages[data.ar_research.recognition_comparison.field_evidence.status.stage || ''] || '历史宁静期筛查' }} · {{ data.ar_research.recognition_comparison.field_evidence.status.processed }} / {{ data.ar_research.recognition_comparison.field_evidence.status.total }} 张</p>
          <p v-if="data.ar_research.recognition_comparison.field_evidence.status.error" class="error">{{ data.ar_research.recognition_comparison.field_evidence.status.error }}</p>
          <p v-if="data.ar_research.recognition_comparison.field_evidence.result">开发图 {{ data.ar_research.recognition_comparison.field_evidence.result.parts.development.images_with_fields }} 张有配准磁场。{{ data.ar_research.recognition_comparison.field_evidence.result.parts.development.outside_verified_disk }} 个候选经双重边界核验完全位于日面外。</p>
          <template v-if="data.ar_research.recognition_comparison.field_evidence.policy">
            <p>候选匹配排序 AP · 仅用图像和预测特征 {{ percent(data.ar_research.recognition_comparison.field_evidence.policy.common_candidate_discrimination.development.point_ap.display) }} · 加入已配准物理磁场 {{ percent(data.ar_research.recognition_comparison.field_evidence.policy.common_candidate_discrimination.development.point_ap.display_and_field) }}。</p>
            <p v-for="(item,name) in data.ar_research.recognition_comparison.field_evidence.policy.outcomes" :key="name">{{ name === 'display' ? '仅图像特征' : '加入物理磁场' }} · 自动匹配 {{ item.score.matched }} 处 · 自动未匹配 {{ item.score.unmatched }} 个 · 转人工复核 {{ item.review }} 个 · 合计需处理 {{ item.remaining_work }} 个。{{ item.passes_gate ? '通过推进门槛。' : '未通过推进门槛。' }}</p>
          </template>
          <p v-if="data.ar_research.recognition_comparison.field_evidence.review">复核队列共 {{ data.ar_research.recognition_comparison.field_evidence.review.candidates }} 个候选，{{ data.ar_research.recognition_comparison.field_evidence.review.reports.prior.nearby }} 个靠近此前 NOAA 通报位置，其中包含被转人工的原正确匹配。邻近位置只提供复核线索。</p>
          <p v-if="data.ar_research.recognition_comparison.field_evidence.candidate_audit">强保护方案仍漏检 {{ data.ar_research.recognition_comparison.field_evidence.candidate_audit.missed }} 处，其中 {{ data.ar_research.recognition_comparison.field_evidence.candidate_audit.miss_causes.no_predicted_pixels || 0 }} 处完全没有预测像素、{{ data.ar_research.recognition_comparison.field_evidence.candidate_audit.miss_causes.fragmented_across_candidates || 0 }} 处零散在多片候选。</p>
          <p v-if="data.ar_research.recognition_comparison.field_evidence.fragment_opportunity">按人工范围回查，{{ data.ar_research.recognition_comparison.field_evidence.fragment_opportunity.area_feasible }} 处碎片可在面积上拼合，其中 {{ data.ar_research.recognition_comparison.field_evidence.fragment_opportunity.box_gaps_within['24'] }} 处的候选外框间距可在 24 像素内连通。实际连接与错并仍待复算。</p>
        </template>
        <template v-if="data.ar_research.recognition_comparison.hard_background">
          <h3>弱小活动区和疑似背景复核</h3>
          <p v-if="data.ar_research.recognition_comparison.hard_background.status.state === 'running'">正在筛查训练图 · {{ data.ar_research.recognition_comparison.hard_background.status.processed }} / {{ data.ar_research.recognition_comparison.hard_background.status.total }} 张</p>
          <p v-if="data.ar_research.recognition_comparison.hard_background.status.error" class="error">{{ data.ar_research.recognition_comparison.hard_background.status.error }}</p>
          <template v-if="data.ar_research.recognition_comparison.hard_background.result">
            <p>在 {{ data.ar_research.recognition_comparison.hard_background.result.images }} 张隔离训练图中找到 {{ data.ar_research.recognition_comparison.hard_background.result.candidate_roles.unmatched_away_from_reference || 0 }} 个远离已有人工范围的高分候选，另有 {{ data.ar_research.recognition_comparison.hard_background.result.small_reference_roles.small_reference_missed || 0 }} 处小活动区未达到匹配要求。</p>
          </template>
          <p v-if="data.ar_research.recognition_comparison.hard_background.extent">逐像素核对后，{{ data.ar_research.recognition_comparison.hard_background.extent.causes.candidate_outline_too_wide || 0 }} 处圈得过宽，{{ data.ar_research.recognition_comparison.hard_background.extent.causes.no_overlap || 0 }} 处完全没有覆盖。利用人工范围作诊断，已有模型分数可以收紧其中 {{ data.ar_research.recognition_comparison.hard_background.extent.label_guided_local_core_pass }} 处。</p>
          <template v-if="data.ar_research.recognition_comparison.hard_background.evidence">
            <p v-if="data.ar_research.recognition_comparison.hard_background.evidence.status.state === 'running'">正在比对同刻和相邻观测 · {{ data.ar_research.recognition_comparison.hard_background.evidence.status.processed }} / {{ data.ar_research.recognition_comparison.hard_background.evidence.status.total }} 处</p>
            <p v-if="data.ar_research.recognition_comparison.hard_background.evidence.status.error" class="error">{{ data.ar_research.recognition_comparison.hard_background.evidence.status.error }}</p>
            <p v-if="data.ar_research.recognition_comparison.hard_background.evidence.result">共复核 {{ data.ar_research.recognition_comparison.hard_background.evidence.result.cases }} 处。其中 {{ data.ar_research.recognition_comparison.hard_background.evidence.result.aligned_cases }} 处有同刻配准磁场、{{ data.ar_research.recognition_comparison.hard_background.evidence.result.continuum_geom_supported }} 处通过同刻连续谱对齐、{{ data.ar_research.recognition_comparison.hard_background.evidence.result.bilateral_measured }} 处可比较前后磁场。{{ data.ar_research.recognition_comparison.hard_background.evidence.result.case_states.repeated_magnetic_structure_pending_review || 0 }} 处未匹配候选有跨时刻磁结构支持，已确认可作训练背景 {{ data.ar_research.recognition_comparison.hard_background.evidence.result.confirmed_backgrounds }} 处。</p>
          </template>
          <p v-if="data.ar_research.recognition_comparison.hard_background.identity">完成 {{ data.ar_research.recognition_comparison.hard_background.identity.cases_with_both_bulletins }} 处前后通报比对，{{ data.ar_research.recognition_comparison.hard_background.identity.cases_with_nearby_positions }} 处找到附近位置记录。未关联的候选继续待复核。</p>
        </template>
        <template v-if="data.ar_research.recognition_comparison.small_extent">
          <h3>小活动区轮廓训练对照</h3>
          <p v-if="data.ar_research.recognition_comparison.small_extent.status.state === 'training'">正在训练 · 已保存 {{ data.ar_research.recognition_comparison.small_extent.run?.completed_epoch || 0 }} / 4 轮</p>
          <p v-if="data.ar_research.recognition_comparison.small_extent.status.state === 'evaluating'">权重已保存 · 正在复算{{ data.ar_research.recognition_comparison.small_extent.status.split === 'hold' ? '留出图' : '开发图' }}</p>
          <p v-if="data.ar_research.recognition_comparison.small_extent.status.state === 'needs_verification'">训练状态待核对</p>
          <p v-if="data.ar_research.recognition_comparison.small_extent.status.error" class="error">{{ data.ar_research.recognition_comparison.small_extent.status.error }}</p>
          <p v-for="(item,split) in data.ar_research.recognition_comparison.small_extent.evaluated" :key="split">{{ split === 'hold' ? '留出图' : '开发图' }} · 小活动区匹配 {{ item.small_baseline }} → {{ item.small_result }} 处 · 总匹配 {{ item.baseline.matched }} → {{ item.result.score.matched }} 处 · 未匹配候选 {{ item.baseline.unmatched }} → {{ item.result.score.unmatched }} 个</p>
          <p v-if="data.ar_research.recognition_comparison.small_extent.evaluated">{{ data.ar_research.recognition_comparison.small_extent.passed ? '通过推进门槛。' : '未通过完整推进门槛。' }}</p>
        </template>
        <template v-if="data.ar_research.recognition_comparison.extent_guard">
          <h3>仅替换过宽的小活动区轮廓</h3>
          <p v-if="data.ar_research.recognition_comparison.extent_guard.status.state === 'running'">正在复算{{ data.ar_research.recognition_comparison.extent_guard.status.stage === 'hold' ? '留出图' : '开发图' }} · {{ data.ar_research.recognition_comparison.extent_guard.status.processed }} / {{ data.ar_research.recognition_comparison.extent_guard.status.total }} 张</p>
          <p v-if="data.ar_research.recognition_comparison.extent_guard.status.error" class="error">{{ data.ar_research.recognition_comparison.extent_guard.status.error }}</p>
          <p v-for="(item,rule) in data.ar_research.recognition_comparison.extent_guard.result?.development" :key="rule">{{ rule.startsWith('small_extent:') ? '小轮廓权重' : '原逐活动区权重' }} · 替换 {{ item.actions }} 处 · 找回 {{ item.gained }} 处 · 丢失 {{ item.lost }} 处 · 小活动区匹配 {{ item.small_before }} → {{ item.small_after }} 处 · 未匹配候选 {{ item.score.unmatched }} 个</p>
          <p v-if="data.ar_research.recognition_comparison.extent_guard.result?.passed">历史宁静期出候选 {{ data.ar_research.recognition_comparison.extent_guard.result.historical_quiet_with_candidates }} / {{ data.ar_research.recognition_comparison.extent_guard.result.historical_quiet_count }} 张。{{ data.ar_research.recognition_comparison.extent_guard.result.passed.length ? '有规则通过完整推进门槛。' : '未通过完整推进门槛。' }}</p>
          <p v-if="data.ar_research.recognition_comparison.extent_guard.review">已重放 {{ data.ar_research.recognition_comparison.extent_guard.review.cases }} 个匹配变化。小轮廓权重有 {{ data.ar_research.recognition_comparison.extent_guard.review.by_source.small_extent.lost.reference_coverage_under_75 || 0 }} 处因裁切后覆盖人工范围不足 75% 而失配。</p>
        </template>
        <template v-if="data.ar_research.recognition_comparison.filter">
          <h3>高检出模型的候选筛选</h3>
          <p v-if="data.ar_research.recognition_comparison.filter.status.state === 'running'">{{ filterStages[data.ar_research.recognition_comparison.filter.status.stage || ''] }} · {{ data.ar_research.recognition_comparison.filter.status.processed }} / {{ data.ar_research.recognition_comparison.filter.status.total }} 张</p>
          <p v-if="data.ar_research.recognition_comparison.filter.status.error" class="error">{{ data.ar_research.recognition_comparison.filter.status.error }}</p>
          <p v-if="data.ar_research.recognition_comparison.filter.hold">留出图匹配 {{ data.ar_research.recognition_comparison.filter.hold.matched }} 处，未匹配候选 {{ data.ar_research.recognition_comparison.filter.hold.unmatched }} 个，另有 {{ data.ar_research.recognition_comparison.filter.hold.review }} 个待复核。</p>
          <template v-if="data.ar_research.recognition_comparison.filter.result">
            <p>开发图匹配 {{ data.ar_research.recognition_comparison.filter.result.development.matched }} 处、漏检 {{ data.ar_research.recognition_comparison.filter.result.development.unmatched_references }} 处、未匹配候选 {{ data.ar_research.recognition_comparison.filter.result.development.unmatched }} 个，另有 {{ data.ar_research.recognition_comparison.filter.result.review }} 个待复核。</p>
            <p>与增强图基线相比找回 {{ data.ar_research.recognition_comparison.filter.result.gained }} 处，丢失 {{ data.ar_research.recognition_comparison.filter.result.lost }} 处。{{ data.ar_research.recognition_comparison.filter.result.passes_gate ? '通过开发推进门槛。' : '未通过完整推进门槛。' }}</p>
          </template>
        </template>
        <template v-if="data.ar_research.recognition_comparison.seed_gate">
          <h3>候选像素分数验证</h3>
          <p v-if="data.ar_research.recognition_comparison.seed_gate.status.state === 'running'">{{ filterStages[data.ar_research.recognition_comparison.seed_gate.status.stage || ''] }} · {{ data.ar_research.recognition_comparison.seed_gate.status.processed }} / {{ data.ar_research.recognition_comparison.seed_gate.status.total }} 张</p>
          <p v-if="data.ar_research.recognition_comparison.seed_gate.status.error" class="error">{{ data.ar_research.recognition_comparison.seed_gate.status.error }}</p>
          <p v-for="(arm,key) in data.ar_research.recognition_comparison.seed_gate.results" :key="key">{{ seedGateName(key) }} · 匹配 {{ arm.score.matched }} 处 · 未匹配候选 {{ arm.score.unmatched }} 个 · {{ arm.hold_qualified ? '通过训练留出检查' : '训练留出检查未通过' }} · 历史宁静期筛查出报 {{ arm.quiet_images_with_candidates }} 张</p>
          <p v-if="data.ar_research.recognition_comparison.seed_gate.passed">{{ data.ar_research.recognition_comparison.seed_gate.passed.length ? '至少一组通过推进门槛。' : '均未通过完整推进门槛。' }}</p>
        </template>
        <template v-if="data.ar_research.recognition_comparison.phase">
          <h3>改变模型采样位置</h3>
          <p v-if="data.ar_research.recognition_comparison.phase.status.state === 'running'">{{ data.ar_research.recognition_comparison.phase.status.split === 'hold' ? '训练留出图' : '开发图' }}复算中 · {{ data.ar_research.recognition_comparison.phase.status.processed }} / {{ data.ar_research.recognition_comparison.phase.status.total }} 张</p>
          <p v-if="data.ar_research.recognition_comparison.phase.status.error" class="error">{{ data.ar_research.recognition_comparison.phase.status.error }}</p>
          <template v-if="data.ar_research.recognition_comparison.phase.development">
            <p>原位置匹配 {{ data.ar_research.recognition_comparison.phase.development.baseline.matched }} 处，未匹配候选 {{ data.ar_research.recognition_comparison.phase.development.baseline.unmatched }} 个。</p>
            <p v-for="(arm,key) in data.ar_research.recognition_comparison.phase.development.arms" :key="key">{{ phaseLabels[key] }} · 匹配 {{ arm.score.matched }} 处 · 找回 {{ arm.gained }} 处 · 丢失 {{ arm.lost }} 处 · 未匹配候选 {{ arm.score.unmatched }} 个</p>
            <p>{{ data.ar_research.recognition_comparison.phase.passed?.length ? '通过开发推进门槛。' : '未通过开发推进门槛。' }}</p>
          </template>
        </template>
        <p v-if="data.ar_research.recognition_comparison.signal">完全漏检 {{ data.ar_research.recognition_comparison.signal.references }} 处，其中 {{ data.ar_research.recognition_comparison.signal.inside_and_measured }} 处在日面内可比。缩到模型输入后，局部灰度对比保留中位数 {{ percent(data.ar_research.recognition_comparison.signal.retention_median ?? undefined) }}。</p>
        <template v-if="data.ar_research.recognition_comparison.instances">
          <h3>按活动区计算覆盖</h3>
          <p v-for="arm in data.ar_research.recognition_comparison.instances.arms" :key="arm.arm">{{ arm.arm === 'instance_coverage' ? '逐活动区训练' : '像素边界对照组' }} · {{ labels[arm.status.state] || arm.status.state }} · 已保存 {{ arm.status.completed_epoch }} / {{ data.ar_research.recognition_comparison.instances.epochs }} 轮<span v-if="arm.status.state === 'running' && arm.status.active_epoch"> · 正在第 {{ arm.status.active_epoch }} 轮</span><span v-if="arm.score"> · 匹配 {{ arm.score.matched }} 处 · 漏检 {{ arm.score.unmatched_references }} 处 · 未匹配候选 {{ arm.score.unmatched }} 个</span></p>
          <p v-if="data.ar_research.recognition_comparison.instances.status.state === 'evaluating'">权重已保存，正在复算候选。</p>
          <p v-if="data.ar_research.recognition_comparison.instances.status.error" class="error">{{ data.ar_research.recognition_comparison.instances.status.error }}</p>
          <p v-if="data.ar_research.recognition_comparison.instances.paired">与同预算对照相比，找回 {{ data.ar_research.recognition_comparison.instances.paired.gained }} 处，丢失 {{ data.ar_research.recognition_comparison.instances.paired.lost }} 处，恢复过去完全漏检的 {{ data.ar_research.recognition_comparison.instances.paired.complete_recovered }} 处。{{ data.ar_research.recognition_comparison.instances.passed ? '通过开发推进门槛。' : '未通过开发推进门槛。' }}</p>
        </template>
        <template v-if="data.ar_research.recognition_comparison.guard">
          <h3>保护原候选的联合识别</h3>
          <p v-if="data.ar_research.recognition_comparison.guard.status.state === 'running'">{{ data.ar_research.recognition_comparison.guard.status.part === 'hold' ? '训练留出图' : '开发图' }}复算中 · {{ data.ar_research.recognition_comparison.guard.status.processed }} / {{ data.ar_research.recognition_comparison.guard.status.total }} 张</p>
          <p v-if="data.ar_research.recognition_comparison.guard.status.error" class="error">{{ data.ar_research.recognition_comparison.guard.status.error }}</p>
          <p v-for="(arm,key) in data.ar_research.recognition_comparison.guard.development?.arms" :key="key">{{ instanceGuardLabels[key] }} · 匹配 {{ arm.score.matched }} 处 · 找回 {{ arm.gained }} 处 · 丢失 {{ arm.lost }} 处 · 未匹配候选 {{ arm.score.unmatched }} 个</p>
        </template>
      </details>
      <details v-if="data.ar_research.published_shape" class="details">
        <summary>AR 论文轮廓复现与新增样本</summary>
        <p>使用人工参考位置的诊断中，原漏检且有足够磁场覆盖的 {{ data.ar_research.published_shape.source_replay.reference_window_diagnostic.baseline_missed_observed }} 处，有 {{ data.ar_research.published_shape.source_replay.reference_window_diagnostic.baseline_missed_matches }} 处能复现合格轮廓。</p>
        <p v-if="data.ar_research.published_shape.source_replay.arms['64_safe_replace']">使用较早 NOAA 通报的位置补检，匹配 {{ data.ar_research.published_shape.source_replay.arms['64_safe_replace'].score.matched }} 处 · 找回 {{ data.ar_research.published_shape.source_replay.arms['64_safe_replace'].gained }} 处 · 未匹配候选 {{ data.ar_research.published_shape.source_replay.arms['64_safe_replace'].score.unmatched }} 个。</p>
        <p v-for="(arm,margin) in data.ar_research.published_shape.anchored_replay?.arms" :key="margin">沿用模型定位、外扩 {{ margin }} 像素后修订 · 匹配 {{ arm.score.matched }} 处 · 找回 {{ arm.gained }} 处 · 丢失 {{ arm.lost }} 处 · 未匹配候选 {{ arm.score.unmatched }} 个。</p>
        <p>{{ data.ar_research.published_shape.approved ? '至少一组通过开发推进门槛。' : '两种自动定位来源均未通过推进门槛。' }}</p>
        <p v-if="data.ar_research.published_shape.new_training">旧训练期筛出 {{ data.ar_research.published_shape.new_training.numbered_candidates }} 个未见过的 NOAA 编号，{{ data.ar_research.published_shape.new_training.candidate_states.awaiting_boundary_review || 0 }} 个已有待审范围，{{ data.ar_research.published_shape.new_training.both_comparable }} 个有两次观测可比。已审核可入训练 {{ data.ar_research.published_shape.new_training.approved_training_references }} 个。</p>
        <p v-if="data.ar_research.published_shape.new_training_pairs">太阳表面坐标对齐后，{{ data.ar_research.published_shape.new_training_pairs.comparable_support || 0 }} 个候选在相隔约一天的磁场观测中有可复核支持。</p>
        <p v-if="data.ar_research.published_shape.new_training_overlap">回查早期训练图后，{{ data.ar_research.published_shape.new_training_overlap.structure_distinct_from_earlier_masks || 0 }} 个候选的磁结构稳定且基本独立于已有范围，{{ data.ar_research.published_shape.new_training_overlap.likely_existing_mask_duplicate || 0 }} 个与旧标注明显重叠。</p>
        <p v-if="data.ar_research.published_shape.new_training_sharp_priority?.shared_patch_manually_review">优先复核组的 {{ data.ar_research.published_shape.new_training_sharp_priority.shared_patch_manually_review }} 幅磁图均涉及多个编号共享同一磁贴片。区域归属由复核确认。</p>
      </details>
      <details v-if="data.ar_research.training_coverage" class="details">
        <summary>AR 训练样本覆盖与配对训练</summary>
        <p>冻结训练集共 {{ data.ar_research.training_coverage.sets.training.images }} 张，小目标 {{ data.ar_research.training_coverage.sets.training.by_target.small.regions }} 处，日缘目标 {{ data.ar_research.training_coverage.sets.training.by_target.near_limb.regions }} 处。已有配准磁场的训练图中，实测弱场小目标 {{ data.ar_research.training_coverage.sets.registered_train_subset.by_target.weak_measured_small.regions }} 处，来自 {{ data.ar_research.training_coverage.sets.registered_train_subset.by_target.weak_measured_small.dates }} 个日期。</p>
        <p v-if="data.ar_research.training_coverage.identity_check">完全漏检案例中 {{ data.ar_research.training_coverage.identity_check.by_continuum_state.contrast_measured || 0 }} 处可核对同刻连续谱。较早的 NOAA 通报配准了 {{ data.ar_research.training_coverage.identity_check.srs_projected_pairs }} 处，其中 {{ data.ar_research.training_coverage.identity_check.srs_projected_within_12px }} 处距人工标注中心 12 像素以内。活动区边界继续复核。</p>
        <template v-if="data.ar_research.training_coverage.local_display">
          <h3>局部灰度校正</h3>
          <p>研究基线匹配 {{ data.ar_research.training_coverage.local_display.baseline.matched }} 处，未匹配候选 {{ data.ar_research.training_coverage.local_display.baseline.unmatched }} 个。</p>
          <p v-for="(arm,key) in data.ar_research.training_coverage.local_display.results" :key="key">{{ inputLabels[key] }} · 匹配 {{ arm.score.matched }} 处 · 未匹配候选 {{ arm.score.unmatched }} 个 · 找回 {{ arm.gained }} 处 · 丢失 {{ arm.lost }} 处</p>
        </template>
        <template v-if="data.ar_research.training_coverage.matched_training.arms.length">
          <h3>训练样本配对</h3>
          <p v-for="arm in data.ar_research.training_coverage.matched_training.arms" :key="arm.arm">{{ arm.arm === 'targeted' ? '重点训练组' : '同预算对照组' }} · {{ arm.coverage.images }} 张 · 小目标 {{ arm.coverage.small }} 处 · {{ labels[arm.status.state] || arm.status.state }} · 已保存 {{ arm.status.completed_epoch }} / {{ data.ar_research.training_coverage.matched_training.epochs }} 轮<span v-if="arm.status.state === 'running' && arm.status.active_epoch"> · 正在第 {{ arm.status.active_epoch }} 轮</span><span v-if="arm.development"> · 开发集匹配 {{ arm.development.matched }} 处 · 漏检 {{ arm.development.unmatched_references }} 处 · 未匹配候选 {{ arm.development.unmatched }} 个</span></p>
          <p v-if="data.ar_research.training_coverage.matched_training.progress.state === 'evaluating'">检查点已保存，正在复算候选。</p>
          <p v-if="data.ar_research.training_coverage.matched_training.progress.error" class="error" role="alert">{{ data.ar_research.training_coverage.matched_training.progress.error }}</p>
          <p v-if="data.ar_research.training_coverage.matched_training.result.state === 'completed'">{{ data.ar_research.training_coverage.matched_training.result.passes_gate ? '通过开发推进门槛。' : '未通过开发推进门槛。' }}</p>
          <p v-if="data.ar_research.training_coverage.matched_training.groups?.small">开发集 {{ data.ar_research.training_coverage.matched_training.groups.small.references }} 处小目标中，对照组找回 {{ data.ar_research.training_coverage.matched_training.groups.small.control_found }} 处，重点训练组找回 {{ data.ar_research.training_coverage.matched_training.groups.small.targeted_found }} 处。</p>
        </template>
      </details>
      <details v-if="data.ar_research.global_selection || data.ar_research.instance_center" class="details">
        <summary>AR 漏检诊断与中心定位</summary>
        <template v-if="data.ar_research.global_selection">
          <p>在训练留出图筛选后，旧候选组合在开发集匹配 {{ data.ar_research.global_selection.global_selection.matched }} 处，漏检 {{ data.ar_research.global_selection.global_selection.unmatched_references }} 处，未匹配候选 {{ data.ar_research.global_selection.global_selection.unmatched }} 个。{{ data.ar_research.global_selection.held_policy ? '已找到训练留出规则。' : '未找到保住原结果的筛选规则，沿用增强图对照。' }}</p>
          <p>借助人工参考，从互不接触的已归档轮廓中选择，可保留全部原匹配并匹配 {{ data.ar_research.global_selection.oracle_preserving_matches }} 处。此项用于检查现有候选的潜力。</p>
          <ul>
            <li v-for="(count,key) in data.ar_research.global_selection.remaining_error_types" :key="key">{{ globalErrorLabels[key] }} {{ count }} 处</li>
          </ul>
        </template>
        <template v-if="data.ar_research.instance_center">
          <p v-if="data.ar_research.instance_center.status.state === 'training'">中心定位试验训练中 · 第 {{ data.ar_research.instance_center.status.epoch }} / {{ data.ar_research.instance_center.status.epochs }} 轮 · {{ data.ar_research.instance_center.status.batch }} / {{ data.ar_research.instance_center.status.batches }} 批</p>
          <p v-else-if="data.ar_research.instance_center.status.state === 'evaluating'">中心定位试验复算 · {{ data.ar_research.instance_center.status.cohort === 'hold' ? '训练留出图' : '开发图' }} · {{ data.ar_research.instance_center.status.images }} / {{ data.ar_research.instance_center.status.total }} 张</p>
          <template v-else-if="data.ar_research.instance_center.result">
            <p>中心定位单独匹配 {{ data.ar_research.instance_center.result.standalone.matched }} 处。补入原预测后找回 {{ data.ar_research.instance_center.result.proposal_score.gained }} 处，丢失 {{ data.ar_research.instance_center.result.proposal_score.lost }} 处，未匹配候选 {{ data.ar_research.instance_center.result.proposal_score.score.unmatched }} 个。</p>
            <p>{{ data.ar_research.instance_center.result.passes_gate ? '通过开发推进门槛。' : '未通过开发推进门槛。' }} {{ data.ar_research.instance_center.result.selected_on_hold == null ? '补检结果使用预设分数线，供诊断。' : '' }}</p>
          </template>
          <p v-else>中心定位试验 · {{ labels[data.ar_research.instance_center.status.state] || data.ar_research.instance_center.status.state }}</p>
          <p v-if="data.ar_research.instance_center.missed_geometry">在 {{ data.ar_research.instance_center.missed_geometry.references }} 处完全漏检中，按人工位置画出的椭圆有 {{ data.ar_research.instance_center.missed_geometry.perfect_ellipse_passes_both }} 处能通过覆盖检查。中心试验在分数线 0.5 以上定位到 {{ data.ar_research.instance_center.missed_geometry.center_at_half_in_central_box }} 处。</p>
          <p v-if="data.ar_research.instance_center.field_summary">完全漏检中 {{ data.ar_research.instance_center.field_summary.count }} 处有可量化的同刻磁场。{{ data.ar_research.instance_center.field_summary.local_surround.measured }} 处能与紧邻区域比较，其中 {{ data.ar_research.instance_center.field_summary.local_surround.gain_at_least_50_gauss }} 处的磁场强度 P95 至少高 50 G。位置和身份仍待复核。</p>
        </template>
      </details>
      <details v-if="data.ar_research.local_growth || data.ar_research.view_selection" class="details">
        <summary>AR 局部增补与三权重筛选</summary>
        <p v-for="(run,key) in data.ar_research.local_growth" :key="key">{{ selectionLabels[key] }} · 匹配 {{ run.score.matched }} 处 · 找回 {{ run.gained }} 处 · 丢失 {{ run.lost }} 处 · {{ run.passes_gate ? '通过开发推进门槛' : '未通过开发推进门槛' }}</p>
        <p v-for="(run,key) in data.ar_research.view_selection" :key="key">{{ selectionLabels[key] }} · 匹配 {{ run.score.matched }} 处 · 找回 {{ run.gained }} 处 · 丢失 {{ run.lost }} 处 · 自动未匹配 {{ run.score.unmatched }} 个<span v-if="run.anchors_for_review != null"> · 原候选另需复核 {{ run.anchors_for_review }} 个</span> · {{ run.passes_gate ? '通过开发推进门槛' : '未通过开发推进门槛' }}</p>
        <template v-if="data.ar_research.three_view_evidence">
          <p>相邻观测复核。前后 {{ data.ar_research.three_view_evidence.hours }} 小时磁图的相关系数用于判断磁结构是否重复出现。活动区身份继续人工复核。</p>
          <p v-for="(group,key) in data.ar_research.three_view_evidence.groups" :key="key">{{ observationLabels[key] }} · {{ group.cases }} 处 · 前后可比 {{ group.bilateral_measured }} 处 · 两侧相关均达到 0.60 的有 {{ group.bilateral_magnetic_screen }} 处 · 通报邻近 {{ group.with_nearby_srs_either }} 处 · 同刻连续谱几何支持 {{ group.continuum_states.supported_display_pair || 0 }} 处</p>
          <p v-for="(arm,key) in data.ar_research.three_view_evidence.policy" :key="key">{{ evidenceLabels[key] }} · 研究对照匹配 {{ arm.score.matched }} 处 · 未匹配 {{ arm.score.unmatched }} 处 · 转人工 {{ arm.manual_review }} 处 · 未匹配与人工复核合计 {{ arm.unmatched_plus_review }} 处</p>
          <p v-for="(patches,key) in data.ar_research.three_view_evidence.tracked_patches" :key="key">{{ observationLabels[key] }} · 同刻 SHARP 补丁覆盖候选至少一半 {{ patches.same_time_patch_covers_half || 0 }} 处 · 缺少已配准补丁 {{ patches.no_verified_patch_on_image || 0 }} 处 · 仅作历史复核</p>
        </template>
      </details>
      <template v-if="data.ar_research.boundary">
        <h3>现用权重边界微调</h3>
        <p>两组从同一权重开始，每组 {{ data.ar_research.boundary.epochs }} 轮，比较活动区边界加权是否减少漏检。</p>
        <p v-for="arm in data.ar_research.boundary.arms" :key="arm.label">{{ arm.label }} · {{ labels[arm.status.state] || arm.status.state }} · 已保存 {{ arm.status.completed_epoch }} / {{ data.ar_research.boundary.epochs }} 轮<span v-if="arm.score"> · 匹配 {{ arm.score.matched }} 处 · 漏检 {{ arm.score.unmatched_references }} 处 · 未匹配候选 {{ arm.score.unmatched }} 个</span></p>
        <p v-if="data.ar_research.boundary.error" class="error" role="alert">{{ data.ar_research.boundary.error }}</p>
        <p v-if="data.ar_research.boundary.passed != null">{{ data.ar_research.boundary.passed ? '通过开发推进门槛' : '未通过开发推进门槛' }}</p>
      </template>
      <p>先比较样本量，再用全量组对照架构。每组 {{ data.ar_research.epochs }} 轮，每轮计划更新 {{ data.ar_research.updates_per_epoch }} 次。区域分数来自同一批 276 张开发图。</p>
      <p v-if="data.ar_research.compute_revision === 'bfloat16_convolution_v1'">本轮三组统一使用 BF16。原 FP16 运行留档供故障追溯。</p>
      <p v-if="data.ar_research.error" class="error" role="alert">{{ data.ar_research.error }}</p>
      <div class="table ar-cohorts"><table><thead><tr><th>训练分组</th><th>状态与已保存轮数</th><th>匹配</th><th>漏检</th><th>未匹配候选</th></tr></thead><tbody>
        <tr v-for="arm in data.ar_research.arms" :key="arm.label"><td>{{ arm.label }} · {{ arm.images }} 张</td><td>{{ labels[arm.status.state] || arm.status.state }} · {{ arm.status.completed_epoch }} / {{ data.ar_research.epochs }} 轮<span v-if="arm.status.state === 'running' && arm.status.active_epoch"> · 第 {{ arm.status.active_epoch }} 轮 {{ arm.status.images_processed ?? 0 }} / {{ arm.status.train_images ?? '—' }} 张</span><span v-if="arm.status.error" class="error"> · {{ arm.status.error }}</span></td><td>{{ arm.score?.matched ?? '—' }}</td><td>{{ arm.score?.unmatched_references ?? '—' }}</td><td>{{ arm.score?.unmatched ?? '—' }}</td></tr>
      </tbody></table></div>
      <h3>全日面上下文架构对照</h3>
      <p>{{ labels[data.ar_research.context.status.state] || data.ar_research.context.status.state }} · 已保存 {{ data.ar_research.context.status.completed_epoch }} / {{ data.ar_research.epochs }} 轮<span v-if="data.ar_research.context.status.error" class="error"> · {{ data.ar_research.context.status.error }}</span></p>
      <template v-if="data.ar_research.context.result">
        <div class="table"><table><thead><tr><th>方案</th><th>查准率</th><th>检出率</th><th>匹配</th><th>漏检</th><th>未匹配候选</th></tr></thead><tbody><tr v-for="(score, key) in data.ar_research.context.result" :key="key"><td>{{ arTrials[key] || key }}</td><td>{{ percent(score.reference_precision) }}</td><td>{{ percent(score.recall) }}</td><td>{{ score.matched }}</td><td>{{ score.unmatched_references }}</td><td>{{ score.unmatched }}</td></tr></tbody></table></div>
        <p>{{ data.ar_research.context.eligible_for_seed_replication ? '已达到补种子复验门槛' : '尚未通过补种子复验门槛' }}。独立盲测另行验收。</p>
      </template>
    </section>
    <FlLearningStudyPanel/>
    <ArchitectureStudyPanel/>
    <p v-if="data && !data.available">{{ data.notice }}</p>
    <template v-if="data?.available">
      <section v-if="data.improvement_study" class="diagnostic-fold" aria-label="独立改进实验进度">
        <h2>{{data.improvement_study.title}}</h2><p>{{data.improvement_study.scope}}</p><p>{{data.improvement_study.status.state==='completed_budget'?'本阶段预算已完成':labels[data.improvement_study.status.state] || data.improvement_study.status.state || '初始化'}} · 已保存 {{data.improvement_study.status.completed_epoch || 0}} 轮 · 最佳{{data.improvement_study.evaluation_label || '训练样本Dice'}} {{percent(data.improvement_study.status.best_validation_dice)}}</p>
        <p>独立于原39项。当前16图检查在同一训练样本评价，不能当作验证或独立测试成绩；不更换当前模型包。</p>
        <p>{{data.improvement_study.budget}}</p><p>{{data.improvement_study.status.error || data.improvement_study.status.reason || data.improvement_study.next_gate}}</p>
        <div v-if="data.improvement_study.decision"><p><strong>{{data.improvement_study.decision.gate_passed?'达到继续验证门槛，尚未发布':'未达到继续门槛：保留现有模型，不扩展该配置'}}</strong></p>
          <table><thead><tr><th>固定第3轮</th><th>验证Dice</th><th>完全未覆盖的参考区域</th><th>至少半数像素被覆盖的区域比例</th></tr></thead><tbody><tr v-for="(row,name) in data.improvement_study.decision.models" :key="name"><td>{{name}}</td><td>{{percent(row.metrics.dice)}}</td><td>{{row.localization.reference_coverage.zero_overlap}} / {{row.localization.reference_coverage.reference}}</td><td>{{percent(row.localization.reference_coverage.half_covered_fraction)}}</td></tr></tbody></table><p>这里的区域是8连通参考区域，不等于独立物理冕洞。验证集用于开发，不能代替新的独立测试。</p>
        </div>
        <details><summary>逐轮学习记录</summary><table><thead><tr><th>轮数</th><th>训练损失</th><th>{{data.improvement_study.evaluation_label || '训练样本Dice'}}</th><th>轮耗时（秒）</th></tr></thead><tbody><tr v-for="row in data.improvement_study.history.slice(-20)" :key="row.epoch"><td>{{row.epoch}}</td><td>{{number(row.train_loss)}}</td><td>{{percent(row.dice)}}</td><td>{{number(row.seconds)}}</td></tr></tbody></table></details>
      </section>
      <TrainingProgressPanel v-if="data.progress" :progress="data.progress" :experiment="data.experiment || ''" />
      <details v-if="data.localization_audit" class="diagnostic-fold"><summary>自动识别质量：大致范围定位检查（完整验证集）</summary>
        <p>框IoU≥0.5的一对一匹配检验范围位置；“覆盖至少一半”检验参考区域像素被找到的程度。两者含义不同，不能当作准确率或独立测试成绩。验证集已用于开发。</p>
        <table><thead><tr><th>模型 / 图像数</th><th>定位召回 / 精确率</th><th>参考区域至少一半被覆盖</th><th>完全未覆盖的参考区域</th><th>无参考重合的预测区域</th></tr></thead><tbody>
          <tr v-for="(row,name) in data.localization_audit.models" :key="name"><td>{{name}} / {{row.images}}</td><td>{{percent(row['box_iou_0.5'].recall)}} / {{percent(row['box_iou_0.5'].precision)}}</td><td>{{percent(row.reference_coverage.half_covered_fraction)}}</td><td>{{row.reference_coverage.zero_overlap}} / {{row.reference_coverage.reference}}</td><td>{{row.predicted_components_without_reference_overlap}}</td></tr>
        </tbody></table><p>连通区域不等于独立太阳物理实例。无参考重合并不能证明物理目标不存在；当前没有独立无目标图像误报率。完整逐图数据见本地out/model-localization目录。</p>
      </details>
      <details v-if="data.test_results" class="diagnostic-fold"><summary>AR/CH首次独立测试结果 · 12项固定模型</summary><p>表中为三个种子的均值，±为标准差（百分点）。测试表现低于验证，模型仅作人工辅助研究候选；不根据测试分数更换模型或阈值。</p><table><thead><tr><th>配置</th><th>测试Dice（区域重合）</th><th>Precision</th><th>Recall</th><th>每种子图像数</th></tr></thead><tbody><tr v-for="row in data.test_results.groups" :key="row.group"><td>{{row.group}}</td><td>{{percent(row.dice_mean)}} ± {{(row.dice_sd*100).toFixed(2)}}</td><td>{{percent(row.precision_mean)}}</td><td>{{percent(row.recall_mean)}}</td><td>{{row.images}}</td></tr></tbody></table><p>详细配对区间、逐模型CSV和限制见下方文件列表中的“AR/CH首次独立测试报告”。</p></details>
      <section class="phases"><article v-for="phase in data.phases" :key="phase.id" :class="phase.state"><b>{{ phase.id }} {{ phase.name }}</b><span>{{ labels[phase.state] || phase.state }}</span><small>{{ phase.gate }}</small></article></section>
      <section class="stats"><article><strong>{{ data.approved_completed ?? data.completed }} / {{ data.approved_total ?? data.total }}</strong><span>本轮完成；原登记 {{data.total}} 项，暂缓 {{data.deferred_total || 0}} 项</span></article><article><strong>{{ active?.id || '暂无运行中的识别任务' }}</strong><span v-if="active">第 {{ active.active_epoch || active.completed_epoch }} 轮 · 本轮 {{ active.images_processed || 0 }} / {{ active.train_images || '—' }} 张</span><span v-else>暂停、失败和完成分别记录</span></article><article><strong>{{ number(active?.resource?.peak_reserved_gib) }} GiB</strong><span>PyTorch 预留显存峰值 / 上限 6 GiB</span></article><article><strong>{{ number(active?.resource?.peak_rss_gib) }} GiB</strong><span>进程树内存峰值 / 上限 20 GiB</span></article></section>
      <div class="columns"><section class="runs"><div class="filters"><h2>识别实验</h2><select v-model="category" aria-label="筛选类别"><option value="all">全部类别</option><option>AR</option><option>CH</option><option>FL</option></select><select v-model="filter" aria-label="筛选状态"><option value="all">全部状态</option><option value="running">运行中</option><option value="completed">已完成</option><option value="not_started">待运行</option><option value="deferred">已暂缓</option><option value="failed">失败</option><option value="paused">已暂停</option></select></div>
        <p class="notice">{{ data.test_unlocked ? '正式测试已解锁；模型与配置不得根据测试分数调整。' : '测试集保持封存：获准实验完成、选型锁定并确认后，才正式评价；暂缓项目不自动启动。' }}</p>
        <div class="table"><table><thead><tr><th>实验编号</th><th>状态</th><th>完成轮数</th><th>最佳验证 Dice</th></tr></thead><tbody><tr v-for="run in visible" :key="run.id" :class="{ selected: selected === run.id }" @click="selectRun(run.id)"><td><button class="link">{{ run.id }}</button></td><td>{{ labels[run.state] || run.state }}</td><td>{{ run.completed_epoch }}</td><td>{{ percent(run.best_validation_dice) }}</td></tr></tbody></table></div>
      </section><section class="details" aria-label="训练模型详情"><h2>{{ selected }}</h2><label class="follow"><input v-model="followCurrent" type="checkbox" aria-label="自动跟随当前或最近训练" @change="followLatest"> 自动跟随当前或最近训练</label><p>{{ labels[detail?.status.state || ''] || '读取中' }} · 最佳轮数 {{ detail?.status.best_epoch || '—' }}</p><p v-if="detail?.status.error" class="error">{{ detail.status.error }}</p><h3>验证 Dice 学习曲线</h3><svg v-if="detail?.metrics.length" viewBox="0 0 640 185" role="img" aria-label="验证Dice随训练轮数变化"><path d="M20 20V160H620" fill="none" stroke="#758299"/><polyline :points="points" fill="none" stroke="#42d3b4" stroke-width="2"/><text x="22" y="15">1.0</text><text x="22" y="178">0</text><text x="570" y="178">epoch</text></svg><p v-else class="notice">尚无完整 epoch；不展示示例曲线。</p><p v-if="detail?.metrics.length">最近一轮 {{ number(detail.metrics[detail.metrics.length-1]?.seconds) }} 秒；这里是开发验证指标，不能当作最终测试结果。</p><details><summary>冻结配置</summary><pre>{{ JSON.stringify(detail?.config || {}, null, 2) }}</pre></details></section></div>
      <section><h2>预测基线与科学门槛 · {{ data.forecast_revision }}</h2><p class="notice">当前仅为原数据参考目录下的回顾性活动区研究。校准采用 2022 年资料，2021 年开发分数不能称为当时可获得的实时预报。完整事件覆盖及历史发布时间尚未通过验收。</p><div class="gates"><article v-for="(gate, name) in data.gates" :key="name"><b>{{ labels[gate.state] || gate.state }}</b><p>{{ gate.reason }}</p></article></div><div class="table"><table><thead><tr><th>预测实验</th><th>开发 PR-AUC（AP）</th><th>开发 TSS</th><th>参考测试 AP</th><th>参考测试 TSS</th><th>参考测试 Brier</th><th>状态</th></tr></thead><tbody><tr v-for="f in data.forecast" :key="f.id"><td>{{ f.id }}</td><td>{{ number(f.validation?.pr_auc_ap) }}</td><td>{{ number(f.validation?.tss) }}</td><td>{{ number(f.test?.pr_auc_ap) }}</td><td>{{ number(f.test?.tss) }}</td><td>{{ number(f.test?.brier) }}</td><td>回顾研究 · {{ labels[f.state] || f.state }}</td></tr></tbody></table></div></section>
    </template>
    <details class="diagnostic-fold"><summary>效果诊断与真实案例（点击展开）</summary><DiagnosticPanel /></details>
  </div>
</template>

<style scoped>
.header-actions{display:flex;gap:8px;flex-wrap:wrap}.follow{display:flex;align-items:center;gap:6px;font-size:12px;margin:8px 0;color:var(--text-secondary)}.diagnostic-fold>summary{cursor:pointer;padding:14px;background:var(--bg-panel);border:1px solid var(--border);border-radius:8px;font-size:14px}.training{overflow:auto;padding:22px;color:var(--text-primary);display:flex;flex-direction:column;gap:18px;background:var(--bg-base)}header,.filters{display:flex;align-items:center;gap:14px;justify-content:space-between}h1{font-size:22px;margin:0}h2{font-size:16px;margin:0 0 10px}h3{font-size:14px}p,small{color:var(--text-secondary);font-size:12px;line-height:1.7}button,select{background:var(--bg-panel);color:var(--text-primary);border:1px solid var(--border);padding:7px 10px;border-radius:5px;cursor:pointer}.phases{display:grid;grid-template-columns:repeat(7,1fr);gap:8px}.phases article,.stats article,.gates article,.runs,.details{background:var(--bg-panel);border:1px solid var(--border);padding:13px;border-radius:8px}.phases article{display:flex;flex-direction:column;gap:8px;font-size:12px}.phases .completed{border-top:3px solid #42d3b4}.phases .running{border-top:3px solid #659df7}.phases .partial{border-top:3px solid #d3a642}.phases small{font-size:11px}.stats{display:grid;grid-template-columns:repeat(4,1fr);gap:10px}.stats article{display:flex;flex-direction:column;gap:8px}.stats strong{font-size:19px}.stats span{font-size:12px;color:var(--text-secondary)}.columns{display:grid;grid-template-columns:1.2fr 1fr;gap:16px}.table{max-height:400px;overflow:auto}table{width:100%;font-size:12px;border-collapse:collapse;text-align:left}td,th{padding:10px;border-bottom:1px solid var(--border);white-space:nowrap}th{position:sticky;top:0;background:var(--bg-panel)}tr.selected{background:#3a7e9120}.link{border:0;padding:0;background:none;color:#74c8ed}svg{width:100%;background:#0d1721}svg text{fill:#9aaabd;font-size:11px}pre{font-size:11px;overflow:auto}.notice{padding:8px 12px;background:#8ca9c512;border-left:3px solid #6384a6}.error{color:#f29494}.gates{display:grid;grid-template-columns:repeat(3,1fr);gap:8px}.gates b{font-size:12px}@media(max-width:1100px){.phases{grid-template-columns:repeat(4,1fr)}.columns{grid-template-columns:1fr}.stats{grid-template-columns:repeat(2,1fr)}}@media(max-width:600px){.training{padding:12px}.phases,.gates{grid-template-columns:repeat(2,1fr)}header{align-items:flex-start}.stats{grid-template-columns:1fr}.stats strong{font-size:16px}.filters{flex-wrap:wrap}}
@media (max-width:600px) {
  .ar-cohorts table { table-layout:fixed; }
  .ar-cohorts th,.ar-cohorts td { white-space:normal; padding:7px 4px; }
  .ar-cohorts th:first-child { width:24%; }
  .ar-cohorts th:nth-child(2) { width:38%; }
}
</style>
