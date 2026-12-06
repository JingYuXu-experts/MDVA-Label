"""Expose the independent improvement study without changing frozen experiment counts."""
from pathlib import Path
import json


def read(path,default=None):
    try:return json.loads(path.read_text(encoding='utf-8'))
    except FileNotFoundError:return default


def verified_ar_status(folder, status, module, output, path_flag='--study', *, lock_path=None):
    if status.get('state')!='running':
        return status
    import psutil

    try:
        owner = read(lock_path if lock_path is not None else output.parent/'.mdva/training-gpu.lock', {})
        process = psutil.Process(status['pid'])
        args = process.cmdline()
        actual = (Path(process.cwd())/args[args.index(path_flag)+1]).resolve()
        verified = owner['pid']==process.pid and abs(process.create_time()-owner['birth'])<.01
        if verified and module in args and actual==folder.resolve():
            return status
    except (psutil.NoSuchProcess, psutil.AccessDenied, KeyError, TypeError, ValueError, IndexError, OSError):
        pass
    return {**status,'state':'needs_verification'}


def native_proposal_report(output, folder):
    plan = read(folder/'protocol.json')
    if not plan:
        return None
    return {'status':verified_ar_status(folder,read(folder/'progress.json',{}),
                                        'mdva.training.ar_native_proposal_study',output,'--output'),
            'fit_images':plan['fit_images'],'hold_images':plan['hold_images'],
            'epochs':plan['epochs'],'updates':plan['updates'],
            'result':read(folder/'summary.json')}


def ar_research_summary(output):
    output = Path(output)
    root = output/'recognition-improvement-20261118'
    grouped = root/'ar-grouped-data-01'
    revised = root/'ar-grouped-data-bf16-01'
    if (revised/'training-protocol.json').is_file():
        grouped = revised
    context = root/'ar-full-disk-context-01'
    protocol = read(grouped/'training-protocol.json', {})
    cohorts = read(grouped/'cohorts.json', {})
    if protocol.get('arm_order')!=['25','50','100'] or cohorts.get('split')!='train':
        return None
    arms = []
    for fraction in ('25','50','100'):
        paths = grouped/f'cohort-{fraction}'
        status = read(paths/'status.json',{'state':'not_started','completed_epoch':0})
        result = read(paths/'development.json',{})
        arms.append({'label':f'{fraction}% 训练样本','images':cohorts['summary'][fraction]['images'],
                     'status':verified_ar_status(grouped,status,'mdva.training.ar_grouped_data_study',output),
                     'score':result.get('score')})
    status = read(context/'candidate/status.json',{'state':'not_started','completed_epoch':0})
    report = read(context/'summary.json',{})
    extent = read(root/'ar-seeded-extent-01/summary.json',{})
    replication = read(root/'ar-seeded-extent-replicate-01/summary.json',{})
    accuracy = None
    if extent.get('state')=='completed' and replication.get('both_archived_seeds_pass'):
        accuracy = {'score':extent['results']['0.4'],'replications':len(replication['results'])+1}
    fine_tune = root/'ar-boundary-finetune-01'
    boundary_plan = read(fine_tune/'protocol.json',{})
    boundary = None
    if boundary_plan:
        cases = []
        for name,title in (('warm_control','普通损失热启动'),('warm_boundary','边界加权热启动')):
            local = fine_tune/name
            saved = read(local/'status.json',{'state':'not_started','completed_epoch':0})
            score = read(local/'development.json',{}).get('score')
            cases.append({'label':title,'status':verified_ar_status(fine_tune,saved,
                          'mdva.training.ar_boundary_finetune',output,'--output'),'score':score})
        boundary = {'arms':cases,'epochs':boundary_plan['epochs'],
                    'error':read(fine_tune/'progress.json',{}).get('error'),
                    'passed':read(fine_tune/'summary.json',{}).get('passes_gate')}
    field_report = read(root/'ar-missed-field-audit-02/summary.json',{})
    replay = root/'ar-weak-contrast-replay-03'
    contrast = read(replay/'s42/summary.json',{})
    quiet = read(replay/'quiet/summary.json',{})
    weak_field = None
    if field_report.get('state')=='completed':
        misses = field_report['groups']['misses']
        replications = []
        for seed in ('s17','s2026'):
            record = read(replay/seed/'summary.json',{})
            if record.get('state')=='completed':
                replications.append({'seed':seed, **record['results']['contrast_stronger']})
        weak_field = {'misses':misses['count'],'measured':misses['states'].get('measured',0),
                      'surround':misses['local_surround'],
                      'trials':contrast.get('results',{}) if contrast.get('state')=='completed' else {},
                      'replications':replications,
                      'quiet':{'images':quiet['images'],'baseline':quiet['baseline_images_with_candidates'],
                               'enhanced':quiet['enhanced_images_with_candidates']} if quiet.get('state')=='completed' else None}
    guard_folder = root/'ar-dual-view-guard-01'
    guard_status = read(guard_folder/'progress.json')
    dual_view = None
    if guard_status:
        guard_report = read(guard_folder/'summary.json',{})
        screening = read(guard_folder/'quiet/summary.json',{})
        growth = read(root/'ar-dual-view-extent-01/summary.json',{})
        dual_view = {'status':verified_ar_status(guard_folder,guard_status,'mdva.training.ar_dual_view_guard',output,'--output'),
                     'baseline':guard_report.get('baseline'),'results':guard_report.get('results'),
                     'quiet':screening.get('results'),'quiet_images':screening.get('images'),
                     'growth':growth.get('results') if growth.get('state')=='completed' else None}
    weak_train_folder = root/'ar-weak-view-finetune-01'
    weak_train_plan = read(weak_train_folder/'protocol.json')
    weak_train = None
    if weak_train_plan:
        cases = []
        for name,title in (('warm_control','同预算轮廓训练'),('weak_view','轮廓训练加弱对比输入')):
            local = weak_train_folder/name
            saved = read(local/'status.json',{'state':'not_started','completed_epoch':0})
            result = read(local/'development.json',{})
            cases.append({'label':title,
                          'status':verified_ar_status(weak_train_folder,saved,'mdva.training.ar_weak_view_finetune',output,'--output'),
                          'score':result.get('score'),'quiet_candidate_images':result.get('quiet_candidate_images'),
                          'quiet_images':result.get('quiet_images')})
        weak_train = {'arms':cases,'epochs':weak_train_plan['epochs'],
                      'progress':read(weak_train_folder/'progress.json',{}),
                      'comparison':read(weak_train_folder/'summary.json',{})}
    roi = root/'ar-roi-refine-01'
    roi_training = read(roi/'training.json',{})
    local_roi = None
    if roi_training.get('state')=='trained':
        corpus = read(root/'ar-roi-corpus-01/summary.json',{})
        evaluation = read(roi/'summary.json',{})
        local_roi = {'corpus':corpus.get('partitions',{}),'training':roi_training['results'],
                     'results':evaluation.get('results',{}),'quiet_images':evaluation.get('quiet_images')}
    local_growth = read(root/'ar-roi-growth-01/summary.json',{})
    ensemble = read(root/'ar-three-view-selection-01/summary.json',{})
    anchored = read(root/'ar-three-view-anchor-01/summary.json',{})
    balanced = read(root/'ar-three-view-balance-01/summary.json',{})
    evidence = read(root/'ar-three-view-observations-02/summary.json',{})
    evidence_policy = read(root/'ar-three-view-evidence-policy-01/summary.json',{})
    sharp_evidence = read(root/'ar-three-view-sharp-01/summary.json',{})
    global_selection = read(root/'ar-three-view-global-01/summary.json',{})
    center_folder = root/'ar-instance-center-pilot-01'
    center = read(center_folder/'summary.json')
    center_status = read(center_folder/'progress.json')
    center_geometry = read(root/'ar-instance-center-review-01/summary.json',{})
    missed_review = read(root/'ar-center-missed-review-02/summary.json',{})
    coverage = read(root/'ar-training-coverage-01/summary.json',{})
    identity_check = read(root/'ar-missed-identity-audit-02/summary.json',{})
    published_shape = read(root/'ar-published-shape-01/summary.json',{})
    anchored_shape = read(root/'ar-anchored-published-shape-01/summary.json',{})
    new_training = read(root/'ar-new-reference-intake-04/summary.json',{})
    new_training_pairs = read(root/'ar-new-reference-pairs-01/summary.json',{})
    new_training_overlap = read(root/'ar-new-reference-overlap-01/summary.json',{})
    new_training_sharp = read(root/'ar-new-reference-sharp-01/summary.json',{})
    local_display = read(root/'ar-local-display-replay-01/summary.json',{})
    match_folder = root/'ar-targeted-training-01'
    train_pair_progress = read(match_folder/'progress.json',{})
    train_pair_result = read(match_folder/'summary.json',{})
    train_pair_specs = read(match_folder/'protocol.json',{})
    paired_breakdown = read(root/'ar-targeted-report-01/summary.json',{})
    phase_path = root/'ar-phase-replay-01'
    phase_state = read(phase_path/'progress.json')
    phase_replay = read(phase_path/'summary.json',{})
    signal_audit = read(root/'ar-sampling-signal-audit-01/summary.json',{})
    instance_path = root/'ar-instance-objective-01'
    instance_report = read(instance_path/'summary.json',{})
    instance_status = read(instance_path/'progress.json')
    instance_plan = read(instance_path/'protocol.json',{})
    instance_guard_path = root/'ar-instance-guard-01'
    instance_guard_state = read(instance_guard_path/'progress.json')
    instance_guard_report = read(instance_guard_path/'summary.json',{})
    objective_filter_path = root/'ar-objective-filter-01'
    objective_filter_state = read(objective_filter_path/'progress.json')
    objective_filter_check = read(objective_filter_path/'fit.json',{})
    objective_filter_report = read(objective_filter_path/'summary.json')
    seed_gate_path = root/'ar-objective-seed-gate-01'
    seed_gate_state = read(seed_gate_path/'progress.json')
    seed_gate_report = read(seed_gate_path/'summary.json',{})
    hard_background_path = root/'ar-hard-background-01'
    hard_background_state = read(hard_background_path/'progress.json')
    hard_background_report = read(hard_background_path/'summary.json')
    hard_evidence_path = root/'ar-hard-background-evidence-01'
    hard_evidence_state = read(hard_evidence_path/'progress.json')
    hard_evidence_report = read(hard_evidence_path/'summary.json')
    small_extent_path = root/'ar-small-extent-training-01'
    small_extent_state = read(small_extent_path/'progress.json')
    small_extent_result = read(small_extent_path/'summary.json',{})
    extent_guard_path = root/'ar-small-extent-guard-01'
    extent_guard_state = read(extent_guard_path/'progress.json')
    extent_guard_result = read(extent_guard_path/'summary.json',{})
    extent_guard_review = read(root/'ar-small-extent-guard-review-01/summary.json')
    field_evidence_path = root/'ar-candidate-field-evidence-01'
    field_evidence_state = read(field_evidence_path/'progress.json')
    field_evidence_result = read(field_evidence_path/'summary.json')
    field_policy = read(root/'ar-candidate-field-policy-01/summary.json')
    field_review = read(root/'ar-candidate-review-srs-01/summary.json')
    protected_audit = read(root/'ar-protected-candidate-audit-01/summary.json')
    fragment_opportunity = read(root/'ar-protected-candidate-audit-01/merge-opportunity.json',{})
    fragment = read(root/'ar-local-fragment-replay-01/summary.json')
    replication_path = root/'ar-fragment-replications-01'
    replication = read(replication_path/'progress.json',{})
    piece_path = root/'ar-piece-coverage-train-03'
    if not (piece_path/'protocol.json').is_file():
        piece_path = root/'ar-piece-coverage-train-02'
    piece_status = read(piece_path/'progress.json',{})
    if piece_status.get('state') in ('training','preparing','evaluating'):
        live = verified_ar_status(piece_path,{**piece_status,'state':'running'},
                                  'mdva.training.ar_piece_coverage_train',output,'--output',lock_path=piece_path/'study.lock')
        if live['state']!='running':
            piece_status = live
    domain_path = root/'ar-input-domain-pair-01'
    domain_status = read(domain_path/'progress.json',{})
    if domain_status.get('state') in ('training','preparing','evaluating'):
        live = verified_ar_status(domain_path,{**domain_status,'state':'running'},
                                  'mdva.training.ar_input_domain_pair',output,'--output',lock_path=domain_path/'study.lock')
        if live['state']!='running':
            domain_status = live
    polarity_path = root/'ar-polarity-pair-train-01'
    polarity_status = read(polarity_path/'progress.json',{})
    if polarity_status.get('state') in ('training','evaluating'):
        live = verified_ar_status(polarity_path,{**polarity_status,'state':'running'},
                                  'mdva.training.ar_polarity_pair_train',output,'--output',lock_path=polarity_path/'study.lock')
        if live['state']!='running':
            polarity_status = live
    novel_path = root/'ar-novel-noaa-train-01'
    novel_status = read(novel_path/'progress.json',{})
    novel_cohort = read(root/'ar-novel-noaa-cohort-01/summary.json')
    fresh_path = root/'ar-fresh-weak-campaign-01'
    fresh_status = read(fresh_path/'progress.json',{})
    if fresh_status.get('state')=='collecting':
        owner=read(fresh_path/'study.lock',{})
        live=verified_ar_status(fresh_path,{**fresh_status,'state':'running','pid':owner.get('pid')},
                                'mdva.training.ar_fresh_weak_campaign',output,'--output',
                                lock_path=fresh_path/'study.lock')
        if live['state']!='running':
            fresh_status=live
    small_campaign_path = root/'ar-fresh-compact-cores-01'
    small_campaign_status = read(small_campaign_path/'progress.json',{})
    if small_campaign_status.get('state')=='collecting':
        owner=read(small_campaign_path/'study.lock',{})
        live=verified_ar_status(small_campaign_path,{**small_campaign_status,'state':'running','pid':owner.get('pid')},
                                'mdva.training.ar_fresh_compact_cores',output,'--output',
                                lock_path=small_campaign_path/'study.lock')
        if live['state']!='running':
            small_campaign_status=live
    if novel_status.get('state') in ('training','evaluating'):
        live = verified_ar_status(novel_path,{**novel_status,'state':'running'},
                                  'mdva.training.ar_novel_noaa_train',output,'--output',lock_path=novel_path/'study.lock')
        if live['state']!='running':
            novel_status = live
    if replication.get('state') in ('training','evaluating'):
        live = verified_ar_status(replication_path,{**replication,'state':'running'},
                                  'mdva.training.ar_fragment_replications',output,'--output',
                                  lock_path=replication_path/'study.lock')
        if live['state']!='running':
            replication = live
    if small_extent_state and small_extent_state['state'] in ('training','evaluating'):
        lock = small_extent_path/'study.lock'
        owner = read(lock,{})
        live = verified_ar_status(small_extent_path,{**small_extent_state,'state':'running','pid':owner.get('pid')},
                                  'mdva.training.ar_small_extent_training',output,'--output',lock_path=lock)
        if live['state']!='running':
            small_extent_state = live
    instance_arms = []
    for name in ('pixel_boundary','instance_coverage'):
        run = instance_path/name
        job = read(run/'status.json')
        if job:
            instance_arms.append({'arm':name,'status':verified_ar_status(instance_path,job,
                                  'mdva.training.ar_instance_objective',output,'--output'),
                                  'score':read(run/'development.json',{}).get('score')})
    train_pair = []
    if train_pair_specs:
        for name in ('matched_control','targeted'):
            folder = match_folder/name
            status = read(folder/'status.json',{'state':'not_started','completed_epoch':0})
            train_pair.append({'arm':name,'status':verified_ar_status(match_folder,status,
                               'mdva.training.ar_targeted_training',output,'--output'),
                               'coverage':train_pair_specs['selection']['counts'][name],
                               'development':read(folder/'development.json',{}).get('score')})
    if center_status and center_status['state'] in ('training','evaluating'):
        owner = read(output.parent/'.mdva/training-gpu.lock',{})
        check = verified_ar_status(center_folder,{**center_status,'state':'running','pid':owner.get('pid')},
                                  'mdva.training.ar_instance_center',output,'--output')
        if check['state']!='running':
            center_status['state'] = check['state']
    view_selection = dict(ensemble.get('results',{}))
    for prefix,report in (('anchor',anchored),('balanced',balanced)):
        if report.get('state')=='completed':
            view_selection.update({f'{prefix}_{name}':row for name,row in report['results'].items()})
    return {'arms':arms,'epochs':protocol['epochs'],'updates_per_epoch':protocol['updates_per_epoch'],
            'compute_revision':protocol.get('compute_revision','original_fp16'),
            'error':read(grouped/'progress.json',{}).get('error'),
            'extent':accuracy,
            'boundary':boundary,
            'weak_field':weak_field,
            'dual_view':dual_view,
            'weak_train':weak_train,
            'local_roi':local_roi,
            'local_growth':local_growth.get('results') if local_growth.get('state')=='completed' else None,
            'view_selection':view_selection or None,
            'global_selection':global_selection if global_selection.get('state')=='completed' else None,
            'recognition_comparison':{
                'fragments':{'baseline':fragment['baseline'],'development':fragment['development'],
                             'transfer':read(root/'ar-fragment-transfer-01/summary.json'),
                             'stability':read(root/'ar-fragment-stability-01/summary.json'),
                             'native':read(root/'ar-fragment-candidate-01/summary.json'),
                             'residuals':read(root/'ar-fragment-residuals-01/summary.json'),
                             'previous_day':read(root/'ar-prior-day-replay-01/summary.json'),
                             'split_trial':read(root/'ar-two-core-split-01/summary.json'),
                             'grouping':read(root/'ar-safe-island-pairing-01/summary.json',{}).get('arms'),
                             'grouping_capacity':read(root/'ar-grouping-capacity-01/summary.json'),
                             'grouping_cases':read(root/'ar-island-pairing-review-01/cases.json',[]),
                             'persistent_coverage':read(root/'ar-persistent-training-coverage-01/summary.json'),
                             'reference_review':read(root/'ar-reference-review-packet-01/summary.json'),
                             'fresh_reference_review':{'status':fresh_status,'result':read(fresh_path/'summary.json')}
                                                      if fresh_status else None,
                             'compact_reference_review':{'status':small_campaign_status,
                                'result':read(small_campaign_path/'summary.json')} if small_campaign_status else None,
                             'unlabelled_core_probe':read(root/'ar-unlabelled-core-probe-01/summary.json'),
                             'fits_boundary_replay':read(root/'ar-fits-weak-boundary-replay-01/summary.json'),
                             'native_proposal':native_proposal_report(output,root/'ar-native-proposal-02'),
                             'candidate_consensus':read(root/'ar-consensus-guard-01/summary.json'),
                             'candidate_gallery_ready':(root/'ar-consensus-guard-01/gallery-receipt.json').is_file(),
                             'split_transfer':read(root/'ar-single-split-transfer-01/summary.json'),
                             'hourly_review':read(root/'ar-hourly-review-01/summary.json'),
                             'hourly_bulletin':read(root/'ar-hourly-bulletin-check-01/summary.json'),
                             'human_workbench':read(root/'ar-trial-workbench-01/summary.json'),
                             'supported_split':read(root/'ar-supported-instance-split-01/summary.json'),
                             'split_gallery_ready':(root/'ar-supported-instance-split-01/examples-receipt.json').is_file(),
                             'sharp_split_identity':read(root/'ar-sharp-split-identity-01/summary.json'),
                             'sharp_guard_hold':read(root/'ar-sharp-guard-hold-01/summary.json'),
                             'sharp_guard_development':read(root/'ar-sharp-guard-development-01/summary.json'),
                             'compact_hold':read(root/'ar-sharp-compact-offline-20261203/summary.json'),
                             'sharp_neighbor_joins':read(root/'ar-sharp-neighbor-joins-01/summary.json'),
                             'sharp_neighbor_gallery_ready':(root/'ar-sharp-neighbor-joins-01/examples-receipt.json').is_file(),
                             'physical_growth_ready':(root/'ar-physical-growth-20261203-v2/report.json').is_file(),
                             'review_trajectory':read(root/'ar-review-trajectory-01/summary.json'),
                             'polarity_replay':read(root/'ar-polarity-equivariance-01/summary.json'),
                             'polarity_training':{'status':polarity_status,'run':read(polarity_path/'alternating/status.json'),
                                                  'result':read(polarity_path/'summary.json')} if polarity_status else None,
                             'novel_noaa':{'cohort':{k:novel_cohort[k] for k in ('replacements','new_hard_noaa','training_images_per_arm')},
                                          'status':novel_status,
                                          'runs':{k:read(novel_path/k/'status.json') for k in ('matched_control','targeted')},
                                          'result':read(novel_path/'summary.json')} if novel_cohort else None,
                             'piece_training':{'status':piece_status,'run':read(piece_path/'pieces/status.json'),
                                               'result':read(piece_path/'summary.json'),
                                               'checkpoint_review':read(root/'ar-piece-checkpoint-review-01/summary.json')} if piece_status else None,
                             'domain_trial':{'status':domain_status,'result':read(domain_path/'summary.json'),
                                             'epoch':read(domain_path/'matched_domain/status.json',{}).get('completed_epoch',0)} if domain_status else None,
                             'acceptance_cases':read(root/'ar-fragment-examples-01/cases.json',[]),
                             'cases':read(root/'ar-local-fragment-review-01/cases.json',[]),
                             'replication':replication,
                             'replicas':{str(seed):res for seed in (42,2026)
                                         if (res:=read(replication_path/f's{seed}/result.json'))}}
                            if fragment and fragment.get('state')=='completed' else None,
                'phase':{'status':verified_ar_status(phase_path,phase_state,'mdva.training.ar_phase_replay',output,'--output'),
                         'development':phase_replay.get('parts',{}).get('development'),
                         'passed':phase_replay.get('passed')} if phase_state else None,
                'signal':signal_audit.get('groups',{}).get('complete_misses'),
                'instances':{'status':instance_status,'epochs':instance_plan.get('epochs'),'arms':instance_arms,
                             'paired':instance_report.get('paired'),'passed':instance_report.get('passes_gate')}
                            if instance_status else None,
                'guard':{'status':verified_ar_status(instance_guard_path,instance_guard_state,
                                                     'mdva.training.ar_instance_guard',output,'--output'),
                         'development':instance_guard_report.get('reports',{}).get('development'),
                         'passed':instance_guard_report.get('passed')} if instance_guard_state else None,
                'filter':{'status':verified_ar_status(objective_filter_path,objective_filter_state,
                                                     'mdva.training.ar_objective_filter',output,'--output'),
                          'hold':objective_filter_check.get('accepted'),
                          'result':objective_filter_report} if objective_filter_state else None,
                'seed_gate':{'status':verified_ar_status(seed_gate_path,seed_gate_state,
                                                      'mdva.training.ar_objective_seed_gate',output,'--output'),
                             'results':seed_gate_report.get('results'),
                             'passed':seed_gate_report.get('passed')} if seed_gate_state else None,
                'hard_background':{
                    'status':verified_ar_status(hard_background_path,hard_background_state,
                                                 'mdva.training.ar_hard_background',output,'--output'),
                    'result':hard_background_report,
                    'extent':read(root/'ar-hard-background-extent-01/summary.json'),
                    'identity':read(root/'ar-hard-background-identity-01/summary.json'),
                    'evidence':{'status':verified_ar_status(hard_evidence_path,hard_evidence_state,
                                                            'mdva.training.ar_hard_background_evidence',output,'--output',
                                                            lock_path=hard_evidence_path/'study.lock'),
                                'result':hard_evidence_report} if hard_evidence_state else None}
                    if hard_background_state else None,
                'small_extent':{'status':small_extent_state,
                               'run':read(small_extent_path/'small_extent/status.json'),
                               'evaluated':small_extent_result.get('evaluated'),
                               'passed':small_extent_result.get('passed')} if small_extent_state else None,
                'extent_guard':{'status':verified_ar_status(extent_guard_path,extent_guard_state,
                                                            'mdva.training.ar_small_extent_guard',output,'--output'),
                                'result':extent_guard_result,'review':extent_guard_review} if extent_guard_state else None,
                'field_evidence':{'status':verified_ar_status(field_evidence_path,field_evidence_state,
                                                              'mdva.training.ar_candidate_field_evidence',output,'--output'),
                                  'result':field_evidence_result,'policy':field_policy,'review':field_review,
                                  'candidate_audit':protected_audit,'fragment_opportunity':fragment_opportunity.get('splits',{}).get('development')}
                                  if field_evidence_state else None}
                if phase_state or instance_status else None,
            'published_shape':{'source_replay':published_shape['results']['development'],
                               'anchored_replay':anchored_shape.get('results',{}).get('development'),
                               'approved':bool(published_shape['passed'] or anchored_shape.get('passed')),
                               'new_training':new_training if new_training.get('state')=='completed' else None,
                               'new_training_pairs':new_training_pairs.get('counts'),
                               'new_training_overlap':new_training_overlap.get('counts'),
                               'new_training_sharp_priority':new_training_sharp.get('candidate_states_by_priority',{}).get('priority')}
                              if published_shape.get('state')=='completed' else None,
            'training_coverage':{'sets':coverage.get('sets'),
                                 'identity_check':identity_check if identity_check.get('state')=='completed' else None,
                                 'local_display':local_display if local_display.get('state')=='completed' else None,
                                 'matched_training':{'arms':train_pair,'progress':train_pair_progress,
                                     'result':train_pair_result,'epochs':train_pair_specs.get('epochs'),
                                     'groups':paired_breakdown.get('groups')}} if coverage else None,
            'instance_center':{'status':center_status,'result':center,
                               'missed_geometry':center_geometry.get('groups',{}).get('no_pixel_overlap'),
                               'field_summary':missed_review.get('field_summary')} if center_status else None,
            'three_view_evidence':{'groups':evidence['counts'],'hours':evidence['offset_hours'][1],
                                   'policy':evidence_policy.get('results'),
                                   'tracked_patches':sharp_evidence.get('groups')} if evidence.get('state')=='completed' else None,
            'context':{'status':verified_ar_status(context,status,'mdva.training.ar_context_study',output),
                       'result':report.get('results'),'eligible_for_seed_replication':report.get('eligible_for_seed_replication')}}


def contrast_summary(output):
    folder = output / 'recognition-improvement-20261118/fl-local-contrast-01'
    plan = read(folder / 'protocol.json', {})
    arms = ('control', 'contrast')
    if plan.get('arms') != list(arms) or plan.get('budget_epochs_per_arm') != 3:
        return None
    statuses = {arm: read(folder / arm / 'run/status.json') for arm in arms}
    if not any(statuses.values()):
        return None

    arm = 'contrast' if statuses['contrast'] else 'control'
    status = statuses[arm]
    if status['state'] == 'running':
        import psutil

        try:
            owner = read(output.parent / '.mdva/training-gpu.lock', {})
            process = psutil.Process(status['pid'])
            args = process.cmdline()
            actual = (Path(process.cwd()) / args[args.index('--study') + 1]).resolve()
            verified = (
                owner['pid'] == status['pid']
                and abs(process.create_time() - owner['birth']) < .01
                and 'mdva.training.fl_contrast_study' in args
                and args[args.index('--arm') + 1] == arm and actual == folder.resolve()
            )
        except (psutil.NoSuchProcess, psutil.AccessDenied, TypeError, KeyError, ValueError, IndexError):
            verified = False
        if not verified:
            status = {**status, 'state': 'needs_verification'}

    label = '原灰度控制组' if arm == 'control' else '局部对比组'
    if status['state'] == 'completed':
        status = {**status, 'state': 'completed_budget', 'reason': None}
    fraction = (
        f'正在处理第 {status["active_epoch"]} 轮，已读 {status["images_processed"]}/{status["train_images"]} 张训练图。'
        if status['state'] == 'running' and 'images_processed' in status else ''
    )
    next_gate = (
        '控制组完成后运行局部对比组，同样训练三轮。'
        if arm == 'control' else '两组都完成后复算第 3 轮，比较区域查准率、检出率及各台站表现。'
    )
    review = read(folder.parent / 'fl-local-contrast-review-01/summary.json', {})
    if review.get('state') == 'completed':
        next_gate = (
            f'第 3 轮开发验证复算完成，区域检出率变动 {review["recall_gain"] * 100:+.2f} 个百分点，'
            f'查准率变动 {review["precision_gain"] * 100:+.2f} 个百分点。'
        )
    return {
        'title': f'暗条局部对比模型对照 · {label}',
        'scope': '3033 张训练图、182 张开发验证图；两组从同一检查点开始。',
        'evaluation_label': '开发验证 Dice', 'active_run': arm,
        'budget': f'每组固定 3 轮。{fraction}', 'next_gate': next_gate,
        'status': status, 'history': [
            {'epoch': row['epoch'], 'train_loss': row['train_loss'],
             'dice': row['validation']['dice'], 'seconds': row['seconds']}
            for row in read(folder / arm / 'run/metrics.json', [])
        ],
    }


def summary(output):
    output = Path(output)
    contrast = contrast_summary(output)
    if contrast:
        return contrast
    folder=output/'recognition-improvement-20261116'
    study=read(folder/'study.json')
    if not study:return None
    run=study.get('active_run','')
    if run not in ('probe','probe-long','development','regional-control','regional-weighted'):return None
    status=read(folder/run/'status.json',{})
    history=read(folder/run/'metrics.json',[])
    decision=read(folder/'regional-decision.json') if run.startswith('regional-') else None
    if decision and status.get('state')=='paused' and status.get('completed_epoch')==3 and status.get('reason')=='本次运行epoch预算用尽':
        status={**status,'raw_state':'paused','state':'completed_budget'}
    if status.get('state')=='running':
        import psutil
        try:
            process=psutil.Process(status['pid'])
            module='mdva.training.regional_train' if run.startswith('regional-') else 'mdva.training.author_train'
            if module not in ' '.join(process.cmdline()):status={**status,'state':'needs_verification'}
        except (psutil.NoSuchProcess,psutil.AccessDenied,KeyError):status={**status,'state':'needs_verification'}
    return {**study,'status':status,'decision':decision,'history':[{'epoch':r['epoch'],'train_loss':r['train_loss'],
        'dice':r['validation']['dice'],'seconds':r['seconds']} for r in history]}
