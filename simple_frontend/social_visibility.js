// ═══════════════════════════════════════════════════════════════════════════
// SOCIAL VISIBILITY & EXECUTIVE PR AUTOPILOT
// ═══════════════════════════════════════════════════════════════════════════

let svCurrentPieceId = null;
let svCurrentTopicId = null;
let svSchedulingPieceId = null;
let svPostPieceId = null;
let svActiveHookText = null;
let svCachedTopics = [];

// Platform definitions (all supported platforms)
const SV_PLATFORMS = [
    { key: 'linkedin',  label: 'LinkedIn',         icon: 'fab fa-linkedin',  color: '#0077b5', automatable: true,  desc: 'Professional network — articles & posts' },
    { key: 'twitter',   label: 'Twitter / X',      icon: 'fab fa-twitter',   color: '#1da1f2', automatable: false, desc: 'Short-form content & thought leadership' },
    { key: 'medium',    label: 'Medium',            icon: 'fab fa-medium',    color: '#00ab6c', automatable: false, desc: 'Long-form articles & blog posts' },
    { key: 'github',    label: 'GitHub',            icon: 'fab fa-github',    color: '#333333', automatable: false, desc: 'Profile README & project showcasing' },
    { key: 'portfolio', label: 'Portfolio / Blog',  icon: 'fas fa-globe',     color: '#6f42c1', automatable: false, desc: 'Personal website or portfolio' },
    { key: 'instagram', label: 'Instagram',         icon: 'fab fa-instagram', color: '#e1306c', automatable: false, desc: 'Visual content & personal brand' },
    { key: 'youtube',   label: 'YouTube',           icon: 'fab fa-youtube',   color: '#ff0000', automatable: false, desc: 'Video content & tutorials' },
    { key: 'facebook',  label: 'Facebook',          icon: 'fab fa-facebook',  color: '#1877f2', automatable: false, desc: 'Community & group engagement' },
];

// ── Panel navigation ──────────────────────────────────────────────────────

function showSocialPanel(panelId, btn) {
    document.querySelectorAll('.social-panel').forEach(p => p.classList.add('d-none'));
    document.querySelectorAll('.social-nav-btn').forEach(b => {
        b.classList.remove('active', 'btn-primary');
        b.classList.add('btn-light');
    });
    const panel = document.getElementById(panelId);
    if (panel) panel.classList.remove('d-none');
    if (btn) { btn.classList.add('active', 'btn-primary'); btn.classList.remove('btn-light'); }
    if (panelId === 'sv-platforms') loadPlatformSetup();
    if (panelId === 'sv-score')     loadVisibilityScore();
    if (panelId === 'sv-article')   loadSavedTopics();
    if (panelId === 'sv-post')      loadSavedTopics();
    if (panelId === 'sv-library')   loadContentLibrary();
    if (panelId === 'sv-calendar')  loadContentCalendar();
}

function loadSocialVisibility() {
    const firstBtn = document.querySelector('.social-nav-btn');
    if (firstBtn) showSocialPanel('sv-platforms', firstBtn);
}

// ── Platform Setup ────────────────────────────────────────────────────────

async function loadPlatformSetup() {
    const container = document.getElementById('svPlatformCards');
    if (!container || !authToken) return;
    try {
        const r = await fetch(`${API_BASE_URL}/social/platforms`, {
            headers: { 'Authorization': `Bearer ${authToken}` }
        });
        const saved = r.ok ? (await r.json()).platforms : [];
        svEnabledPlatforms = saved;
        renderPlatformCards(saved);
    } catch (_) {
        renderPlatformCards([]);
    }
}

function renderPlatformCards(savedConfigs) {
    const container = document.getElementById('svPlatformCards');
    if (!container) return;
    const configMap = {};
    savedConfigs.forEach(c => { configMap[c.platform] = c; });

    container.innerHTML = SV_PLATFORMS.map(p => {
        const saved = configMap[p.key] || {};
        // Default LinkedIn to enabled with Browser Automation if user hasn't configured platforms yet
        const enabled = saved.enabled !== undefined ? saved.enabled : (p.key === 'linkedin');
        const autoType = saved.automation_type || (p.key === 'linkedin' ? 'browser' : 'none');
        const handle = saved.platform_handle || '';
        const automationBadge = autoType === 'api'
            ? `<span class="badge bg-success"><i class="fas fa-bolt me-1"></i>API Connected</span>`
            : autoType === 'browser'
            ? `<span class="badge bg-primary"><i class="fas fa-robot me-1"></i>Playwright Auto-Post Active</span>`
            : p.automatable
            ? `<span class="badge bg-warning text-dark"><i class="fas fa-hand-pointer me-1"></i>Manual (Automation available)</span>`
            : `<span class="badge bg-light text-muted border">Manual / Copy &amp; Open</span>`;

        return `
        <div class="col-md-6 col-lg-3">
          <div class="card border-0 shadow-sm h-100 sv-platform-card ${enabled ? 'border-start border-3' : ''}"
               style="${enabled ? `border-color:${p.color}!important;` : 'opacity:0.75;'}" data-platform="${p.key}">
            <div class="card-body p-3">
              <div class="d-flex justify-content-between align-items-start mb-2">
                <div class="d-flex align-items-center gap-2">
                  <i class="${p.icon} fa-lg" style="color:${p.color};width:20px;"></i>
                  <span class="fw-semibold small">${p.label}</span>
                </div>
                <div class="form-check form-switch mb-0">
                  <input class="form-check-input sv-platform-toggle" type="checkbox"
                         id="svPlatform_${p.key}" data-platform="${p.key}"
                         ${enabled ? 'checked' : ''}
                         onchange="togglePlatformCard(this)">
                </div>
              </div>
              <div class="text-muted mb-2" style="font-size:0.72rem;">${p.desc}</div>
              <div class="mb-2">${automationBadge}</div>
              <div class="sv-platform-details ${enabled ? '' : 'd-none'}" id="svPlatformDetails_${p.key}">
                <input type="text" class="form-control form-control-sm mt-2 sv-platform-handle"
                       data-platform="${p.key}"
                       placeholder="@handle or profile URL"
                       value="${handle}">
                ${p.automatable ? `
                <div class="mt-2">
                  <select class="form-select form-select-sm sv-platform-auto" data-platform="${p.key}">
                    <option value="browser" ${autoType === 'browser' ? 'selected' : ''}>Browser automation (Playwright)</option>
                    <option value="none" ${autoType === 'none' ? 'selected' : ''}>Manual posting</option>
                    <option value="api" ${autoType === 'api' ? 'selected' : ''}>API</option>
                  </select>
                </div>` : ''}
              </div>
            </div>
          </div>
        </div>`;
    }).join('');
}

function togglePlatformCard(checkbox) {
    const key = checkbox.dataset.platform;
    const details = document.getElementById(`svPlatformDetails_${key}`);
    const card = checkbox.closest('.sv-platform-card');
    const platform = SV_PLATFORMS.find(p => p.key === key);
    if (checkbox.checked) {
        details?.classList.remove('d-none');
        if (platform) {
            card.style.opacity = '1';
            card.classList.add('border-start', 'border-3');
            card.style.borderColor = platform.color + '!important';
        }
    } else {
        details?.classList.add('d-none');
        card.style.opacity = '0.75';
        card.classList.remove('border-start', 'border-3');
    }
}

async function savePlatformConfig() {
    if (!authToken) return;
    const platforms = SV_PLATFORMS.map(p => {
        const enabled = document.getElementById(`svPlatform_${p.key}`)?.checked || false;
        const handle = document.querySelector(`.sv-platform-handle[data-platform="${p.key}"]`)?.value?.trim() || null;
        const autoEl = document.querySelector(`.sv-platform-auto[data-platform="${p.key}"]`);
        const automation_type = autoEl ? autoEl.value : 'none';
        return { platform: p.key, enabled, platform_handle: handle, automation_type };
    });
    try {
        const r = await fetch(`${API_BASE_URL}/social/platforms`, {
            method: 'POST',
            headers: { 'Authorization': `Bearer ${authToken}`, 'Content-Type': 'application/json' },
            body: JSON.stringify({ platforms })
        });
        if (r.ok) {
            svEnabledPlatforms = platforms;
            showToast('Platform settings saved!', 'success');
        } else {
            showToast('Save failed', 'danger');
        }
    } catch (_) { showToast('Save failed', 'danger'); }
}

// ── Platform publishing & Playwright Auto-Poster ──────────────────────────

let svEnabledPlatforms = [];

function getPlatformPublishUrl(platform, contentType) {
    const urls = {
        linkedin:  contentType === 'article' ? 'https://www.linkedin.com/article/new/' : 'https://www.linkedin.com/feed/',
        twitter:   'https://x.com/compose/post',
        medium:    'https://medium.com/new-story',
        instagram: 'https://www.instagram.com/',
        facebook:  'https://www.facebook.com/',
        youtube:   'https://studio.youtube.com/',
    };
    return urls[platform] || null;
}

function getRelevantPlatforms(contentType) {
    const map = {
        post:          ['linkedin', 'twitter', 'instagram', 'facebook'],
        article:       ['linkedin', 'medium', 'portfolio'],
        thread:        ['twitter'],
        about_section: ['linkedin', 'github', 'portfolio'],
    };
    return map[contentType] || ['linkedin', 'twitter'];
}

async function renderPublishTargets(containerId, sectionId, contentType) {
    const container = document.getElementById(containerId);
    const section = document.getElementById(sectionId);
    if (!container || !section) return;

    let platforms = svEnabledPlatforms;
    if (!platforms.length && authToken) {
        try {
            const r = await fetch(`${API_BASE_URL}/social/platforms`, {
                headers: { 'Authorization': `Bearer ${authToken}` }
            });
            if (r.ok) {
                const data = await r.json();
                svEnabledPlatforms = data.platforms || [];
                platforms = svEnabledPlatforms;
            }
        } catch (_) {}
    }

    const relevant = getRelevantPlatforms(contentType);
    let enabledRelevant = platforms.filter(p => p.enabled && relevant.includes(p.platform));
    // Default LinkedIn card if no explicit platform config has been saved yet
    if (!enabledRelevant.length && relevant.includes('linkedin')) {
        enabledRelevant = [{ platform: 'linkedin', enabled: true, automation_type: 'browser' }];
    }

    const platformMeta = {};
    SV_PLATFORMS.forEach(p => { platformMeta[p.key] = p; });

    container.innerHTML = enabledRelevant.map(cfg => {
        const meta = platformMeta[cfg.platform] || { icon: 'fas fa-globe', color: '#6c757d', label: cfg.platform };
        const publishUrl = cfg.platform_url || getPlatformPublishUrl(cfg.platform, contentType);
        const handleLabel = cfg.platform_handle ? `<span class="text-muted" style="font-size:.7rem;">${cfg.platform_handle}</span>` : '';

        return `
        <div class="col-md-6 col-lg-4">
          <div class="card border-0 shadow-sm h-100" style="border-left:3px solid ${meta.color}!important;">
            <div class="card-body p-3">
              <div class="d-flex align-items-center gap-2 mb-2">
                <i class="${meta.icon}" style="color:${meta.color};font-size:1.1rem;width:18px;"></i>
                <span class="fw-semibold small">${meta.label}</span>
                ${handleLabel}
              </div>
              <div class="d-flex gap-2 flex-wrap">
                ${cfg.platform === 'linkedin'
                    ? `<button class="btn btn-sm btn-primary fw-semibold" style="font-size:.78rem;"
                         onclick="autoPostToPlatform('linkedin')">
                         <i class="fas fa-robot me-1"></i>Auto-Post Now
                       </button>`
                    : ''
                }
                <button class="btn btn-sm fw-semibold btn-outline-secondary" style="font-size:.78rem;"
                  onclick="copyAndOpenPlatform('${cfg.platform}', '${publishUrl || ''}')">
                  <i class="fas fa-external-link-alt me-1"></i>Copy &amp; Open
                </button>
              </div>
            </div>
          </div>
        </div>`;
    }).join('');

    section.classList.remove('d-none');
}

async function copyAndOpenPlatform(platform, url) {
    const postBody  = document.getElementById('svPostBody')?.value?.trim();
    const artTitle  = document.getElementById('svEditorTitle')?.value?.trim();
    const artBody   = document.getElementById('svEditorBody')?.value?.trim();

    const body  = postBody || artBody || '';
    const title = artTitle || '';

    const hashtagEls = document.querySelectorAll('#svPostHashtags .badge, #svHashtagsContainer .badge');
    const hashtags = Array.from(hashtagEls)
        .map(b => b.childNodes[0]?.textContent?.trim() || b.textContent.replace('×', '').trim())
        .filter(Boolean)
        .map(t => t.startsWith('#') ? t : '#' + t)
        .join(' ');

    const fullContent = [title, body, hashtags].filter(Boolean).join('\n\n').trim();

    try {
        await navigator.clipboard.writeText(fullContent);
        showToast(`✓ Copied with hashtags! Opening ${platform}…`, 'success');
    } catch (_) {
        showToast('Could not auto-copy — select and copy the text manually, then open the platform.', 'warning');
    }

    if (url) {
        setTimeout(() => window.open(url, '_blank'), 400);
    }
}

async function autoPostToPlatform(platform) {
    if (platform !== 'linkedin') {
        showToast(`Auto-Post for ${platform} is not yet automated — use Copy & Open.`, 'info');
        return;
    }
    // Determine active piece ID (Post Composer vs Article Studio)
    const activePostPanel = !document.getElementById('sv-post')?.classList.contains('d-none');
    const pieceId = activePostPanel ? (svPostPieceId || svCurrentPieceId) : (svCurrentPieceId || svPostPieceId);
    if (!pieceId) {
        showToast('Generate or select a content piece first before auto-posting.', 'warning');
        return;
    }
    await autoPostPieceNow(pieceId);
}

async function autoPostPieceNow(pieceId) {
    if (!pieceId) {
        showToast('Generate or save your content piece first.', 'warning');
        return;
    }
    if (!authToken) {
        showToast('Please log in first.', 'danger');
        return;
    }

    // Save any unsaved edits in the active editor before publishing
    if (pieceId === svCurrentPieceId && document.getElementById('svEditorBody')?.value) {
        await saveSocialDraft(true);
    } else if (pieceId === svPostPieceId && document.getElementById('svPostBody')?.value) {
        await savePostDraft(true);
    }

    showToast('Launching Playwright LinkedIn Auto-Poster… publishing on your behalf…', 'info');
    try {
        const r = await fetch(`${API_BASE_URL}/social/content/${pieceId}/publish`, {
            method: 'POST',
            headers: { 'Authorization': `Bearer ${authToken}` }
        });
        const data = await r.json().catch(() => ({}));
        if (!r.ok) {
            throw new Error(data.detail || `Auto-post failed (${r.status})`);
        }
        showToast(`✓ Published to LinkedIn!`, 'success');
        if (!document.getElementById('sv-library')?.classList.contains('d-none')) loadContentLibrary();
        if (!document.getElementById('sv-calendar')?.classList.contains('d-none')) loadContentCalendar();
        if (!document.getElementById('sv-score')?.classList.contains('d-none')) loadVisibilityScore();
    } catch (e) {
        showToast('LinkedIn Auto-Post: ' + e.message, 'warning');
    }
}

// ── Unified Visibility & Portal Algorithm Score (#sv-score) ───────────────

async function loadVisibilityScore() {
    const el = document.getElementById('svScoreContent');
    if (!el || !authToken) return;
    try {
        const r = await fetch(`${API_BASE_URL}/social/dashboard`, {
            headers: { 'Authorization': `Bearer ${authToken}` }
        });
        if (!r.ok) throw new Error('Could not load visibility data');
        const d = await r.json();
        const score = d.visibility_score || 0;
        const velocityScore = d.content_velocity_score || 0;
        const audit = d.profile_audit || null;
        const auditScore = audit ? (audit.overall_score || 0) : 0;

        const color = score >= 70 ? '#198754' : score >= 40 ? '#fd7e14' : '#dc3545';
        const circ = 2 * Math.PI * 54;
        const offset = circ - (score / 100) * circ;

        const platformBars = Object.entries(d.by_platform || {}).map(([p, n]) => `
            <div class="d-flex justify-content-between align-items-center mb-1">
                <span class="small text-capitalize">${p}</span>
                <div class="d-flex align-items-center gap-2">
                    <div class="progress flex-grow-1" style="width:80px;height:6px;">
                        <div class="progress-bar" style="width:${Math.min(n * 20, 100)}%;background:${color};"></div>
                    </div>
                    <span class="small fw-bold">${n}</span>
                </div>
            </div>`).join('');

        const hotThemesBadges = (d.market_hot_themes || []).map(t =>
            `<span class="badge bg-light text-dark border me-1 mb-1">${t}</span>`
        ).join('') || '<span class="text-muted small">Run Brand Audit to detect top market keywords</span>';

        const auditCardHtml = audit ? `
            <div class="card border-0 shadow-sm p-4 mt-4">
              <div class="d-flex justify-content-between align-items-center mb-3 flex-wrap gap-2">
                <div>
                  <h6 class="fw-bold mb-0"><i class="fab fa-linkedin text-primary me-2"></i>3-Tier Portal Algorithm &amp; Profile Brand Audit</h6>
                  <div class="text-muted extra-small">Evaluated against ESCO + Lightcast + Live Swiss Executive Job Demand</div>
                </div>
                <div class="d-flex gap-2">
                  <span class="badge bg-primary">Profile Score: ${audit.overall_score}/100</span>
                  <span class="badge bg-info text-dark">Recruiter Search Visibility: ${audit.recruiter_visibility_score}/100</span>
                </div>
              </div>
              <div class="p-3 rounded mb-3" style="background:#f0f7ff;border-left:4px solid #0077b5;">
                <div class="d-flex justify-content-between align-items-center mb-1">
                  <span class="extra-small text-uppercase fw-bold text-primary">Recommended 3-Tier Algorithm Headline</span>
                  <button class="btn btn-sm btn-outline-primary py-0 px-2" style="font-size:0.72rem;"
                    onclick="navigator.clipboard.writeText('${(audit.headline_suggested || '').replace(/'/g, "\\'")}');showToast('Headline copied!','success');">
                    <i class="fas fa-copy me-1"></i>Copy Headline
                  </button>
                </div>
                <div class="fw-bold small text-dark">${audit.headline_suggested || '—'}</div>
                <div class="text-muted extra-small mt-1">Current: ${audit.headline_current || '—'}</div>
              </div>
              <div class="row g-3">
                <div class="col-md-6">
                  <div class="small fw-bold text-uppercase text-muted mb-2">High-Demand Market Capabilities to Target in Posts</div>
                  <ul class="small ps-3 mb-0">
                    ${(audit.gaps || []).map(g => `
                      <li class="mb-1">
                        <strong>${g.capability}</strong> <span class="badge bg-warning text-dark">${g.market_demand_pct}% Demand</span>
                        <button class="btn btn-link btn-sm p-0 ms-1" style="font-size:0.75rem;"
                          onclick="writePostForGap('${(g.capability || '').replace(/'/g, "\\'")}')">Write Post →</button>
                      </li>`).join('') || '<li class="text-success">All top 10 market capabilities covered!</li>'}
                  </ul>
                </div>
                <div class="col-md-6">
                  <div class="small fw-bold text-uppercase text-muted mb-2">Priority Brand Actions</div>
                  <ol class="small ps-3 mb-0">
                    ${(audit.action_items || []).slice(0, 4).map(a => `<li class="mb-1">${a}</li>`).join('')}
                  </ol>
                </div>
              </div>
            </div>
        ` : `
            <div class="card border-0 shadow-sm p-4 mt-4 bg-light">
              <div class="d-flex justify-content-between align-items-center flex-wrap gap-2">
                <div>
                  <h6 class="fw-bold mb-1"><i class="fas fa-search-dollar text-primary me-2"></i>3-Tier Recruiter Algorithm Audit Not Run Yet</h6>
                  <div class="small text-muted">Audit your profile against top Swiss employer demand to unlock your suggested 3-Tier Headline and missing keyword radar.</div>
                </div>
                <button class="btn btn-primary btn-sm" onclick="openLinkedInAudit()">
                  <i class="fas fa-bolt me-1"></i>Run 3-Tier Brand Audit Now
                </button>
              </div>
            </div>
        `;

        el.innerHTML = `
        <div class="row g-4">
          <div class="col-md-4">
            <div class="card border-0 shadow-sm text-center p-4 h-100">
              <svg viewBox="0 0 120 120" width="140" class="mx-auto mb-3">
                <circle cx="60" cy="60" r="54" fill="none" stroke="#e9ecef" stroke-width="10"/>
                <circle cx="60" cy="60" r="54" fill="none" stroke="${color}" stroke-width="10"
                  stroke-dasharray="${circ}" stroke-dashoffset="${offset}"
                  stroke-linecap="round" transform="rotate(-90 60 60)"/>
                <text x="60" y="65" text-anchor="middle" font-size="26" font-weight="700" fill="${color}">${score}</text>
                <text x="60" y="82" text-anchor="middle" font-size="10" fill="#6c757d">/100</text>
              </svg>
              <div class="fw-bold fs-5">Combined Visibility Score</div>
              <div class="mt-1">
                <span class="badge bg-primary">${d.seniority_label || d.seniority_tier || 'L3'}</span>
                <span class="badge bg-light text-dark border ms-1">${d.experience_years || 20}+ yrs exp</span>
              </div>
              <div class="text-muted mt-2 px-2" style="font-size:0.74rem;">
                Profile Brand Readiness: <strong>${auditScore}/100</strong> · Content Velocity: <strong>${velocityScore}/100</strong>
              </div>
            </div>
          </div>
          <div class="col-md-4">
            <div class="card border-0 shadow-sm p-4 h-100">
              <div class="fw-bold mb-3">Content Pipeline</div>
              ${[['Published', d.published, 'success'], ['Scheduled (Autopilot)', d.scheduled, 'primary'],
                 ['Drafts', d.drafts, 'secondary'], ['Strategic Topics Bank', d.topics_available, 'info']]
                .map(([l, v, c]) => `<div class="d-flex justify-content-between align-items-center mb-2">
                  <span class="small">${l}</span><span class="badge bg-${c} rounded-pill">${v}</span></div>`).join('')}
              ${d.avg_ai_quality_score ? `<div class="small text-muted mt-2">Avg AI Authority Score: <strong>${d.avg_ai_quality_score}/10</strong></div>` : ''}
              ${d.next_scheduled ? `<div class="small text-primary fw-semibold mt-1"><i class="fas fa-clock me-1"></i>Next Auto-Post: ${new Date(d.next_scheduled).toLocaleString()}</div>` : ''}
            </div>
          </div>
          <div class="col-md-4">
            <div class="card border-0 shadow-sm p-4 h-100">
              <div class="fw-bold mb-2">Target Algorithm Keywords</div>
              <div class="mb-3">${hotThemesBadges}</div>
              <div class="fw-bold mb-2 small text-muted text-uppercase">By Platform</div>
              ${platformBars || '<div class="text-muted small">No content yet</div>'}
              <div class="mt-3 pt-3 border-top d-grid gap-2">
                <button class="btn btn-primary btn-sm" onclick="runWeeklyAutopilotCampaign()">
                  <i class="fas fa-rocket me-1"></i>1-Click Weekly PR Autopilot
                </button>
              </div>
            </div>
          </div>
        </div>
        ${auditCardHtml}`;
    } catch (e) {
        el.innerHTML = `<div class="alert alert-warning">${e.message}</div>`;
    }
}

function writePostForGap(capabilityName) {
    showSocialPanel('sv-post', document.querySelector('[data-panel="sv-post"]'));
    const input = document.getElementById('svPostTopic');
    if (input) {
        input.value = `Executive Playbook: Delivering measurable business outcomes in ${capabilityName}`;
        input.focus();
    }
}

// ── Topics (Persisted & Auto-Loaded across Article Studio + Post Composer) ─

async function loadSavedTopics() {
    if (!authToken) return;
    try {
        const r = await fetch(`${API_BASE_URL}/social/topics`, {
            headers: { 'Authorization': `Bearer ${authToken}` }
        });
        if (!r.ok) return;
        const { topics } = await r.json();
        svCachedTopics = topics || [];
        if (svCachedTopics.length) {
            renderTopicsGrid(svCachedTopics);
            renderPostQuickTopics(svCachedTopics);
        }
    } catch (_) {}
}

async function suggestTopics() {
    const grid = document.getElementById('svTopicsGrid');
    const altitude = document.getElementById('svTopicAltitude')?.value || document.getElementById('svPostAltitude')?.value || '';
    if (grid) {
        grid.innerHTML = '<div class="col-12 text-center py-3"><i class="fas fa-spinner fa-spin me-2"></i>AI is analyzing your 3-Tier Competency Matrix &amp; Swiss market demand gaps…</div>';
    }
    showToast('Generating high-authority topics aligned with your 3-Tier Ontology & Market Demand…', 'info');
    try {
        const qs = altitude ? `?altitude=${encodeURIComponent(altitude)}` : '';
        const r = await fetch(`${API_BASE_URL}/social/topics/suggest${qs}`, {
            method: 'POST', headers: { 'Authorization': `Bearer ${authToken}` }
        });
        if (!r.ok) throw new Error('Topic generation failed');
        const { topics } = await r.json();
        svCachedTopics = topics || [];
        renderTopicsGrid(svCachedTopics);
        renderPostQuickTopics(svCachedTopics);
        showToast(`Generated ${svCachedTopics.length} strategic topics!`, 'success');
    } catch (e) {
        if (grid) grid.innerHTML = `<div class="col-12"><div class="alert alert-danger">${e.message}</div></div>`;
        showToast(e.message, 'danger');
    }
}

const CATEGORY_COLORS = {
    thought_leadership: 'primary', how_to: 'success',
    case_study: 'warning', career_story: 'info', industry_insight: 'secondary'
};

function renderTopicsGrid(topics) {
    const grid = document.getElementById('svTopicsGrid');
    if (!grid) return;
    if (!topics || !topics.length) {
        grid.innerHTML = '<div class="col-12 text-muted small text-center py-3">Click "AI Suggest Topics" to generate ideas from your profile &amp; market demand</div>';
        return;
    }
    grid.innerHTML = topics.map(t => `
        <div class="col-md-6 col-lg-4">
          <div class="card border-0 shadow-sm topic-card h-100" style="cursor:pointer;transition:all .15s;"
               onclick="selectTopic(${t.id}, '${(t.title || '').replace(/'/g, "\\'")}', this)"
               data-topic-id="${t.id}">
            <div class="card-body p-3">
              <div class="d-flex justify-content-between align-items-start mb-2">
                <span class="badge bg-${CATEGORY_COLORS[t.category] || 'secondary'} text-capitalize small">
                  ${(t.category || '').replace(/_/g, ' ')}
                </span>
                <span class="badge bg-light text-dark border small">${t.relevance_score}/10</span>
              </div>
              <div class="fw-semibold small mb-1" style="line-height:1.4;">${t.title}</div>
              <div class="text-muted" style="font-size:0.75rem;line-height:1.4;">${(t.summary || '').substring(0, 140)}</div>
              <div class="mt-2">
                <span class="badge ${t.source === 'user_provided' ? 'bg-success' : 'bg-light text-dark border'} small">
                  ${t.source === 'user_provided' ? '✓ Your topic' : '3-Tier SEO Topic'}
                </span>
                ${t.used ? '<span class="badge bg-light text-success border small ms-1">Used</span>' : ''}
              </div>
            </div>
          </div>
        </div>`).join('');
}

function renderPostQuickTopics(topics) {
    const container = document.getElementById('svPostQuickTopics');
    if (!container) return;
    if (!topics || !topics.length) {
        container.innerHTML = '<span class="text-muted extra-small">Click "Refresh AI Topics" above to load strategic topic pills.</span>';
        return;
    }
    container.innerHTML = topics.slice(0, 8).map(t => `
        <button type="button" class="btn btn-outline-secondary btn-sm py-0 px-2 text-truncate"
          style="font-size:0.72rem;max-width:100%;"
          title="${(t.summary || '').replace(/"/g, '&quot;')}"
          onclick="document.getElementById('svPostTopic').value='${(t.title || '').replace(/'/g, "\\'")}'">
          <i class="fas fa-bolt text-primary me-1"></i>${t.title}
        </button>
    `).join('');
}

function selectTopic(topicId, topicTitle, cardEl) {
    document.querySelectorAll('.topic-card').forEach(c => {
        c.style.borderColor = ''; c.style.boxShadow = ''; c.style.background = '';
    });
    if (cardEl) {
        cardEl.style.borderColor = '#0d6efd';
        cardEl.style.boxShadow = '0 0 0 2px rgba(13,110,253,.25)';
        cardEl.style.background = '#f0f5ff';
    }
    svCurrentTopicId = topicId;
    const badge = document.getElementById('svSelectedTopicBadge');
    if (badge) badge.textContent = topicTitle;
    const fp = document.getElementById('svFormatPanel');
    if (fp) fp.style.removeProperty('display');
    const ct = document.getElementById('svCustomTopic');
    if (ct) ct.value = '';
}

function useCustomTopic() {
    const val = document.getElementById('svCustomTopic')?.value?.trim();
    if (!val) { showToast('Enter a topic first', 'warning'); return; }
    svCurrentTopicId = null;
    document.querySelectorAll('.topic-card').forEach(c => {
        c.style.borderColor = ''; c.style.boxShadow = ''; c.style.background = '';
    });
    const badge = document.getElementById('svSelectedTopicBadge');
    if (badge) badge.textContent = val;
    const fp = document.getElementById('svFormatPanel');
    if (fp) fp.style.removeProperty('display');
}

// ── Article generation & 1-Click Content Multiplier ───────────────────────

async function generateSocialContent() {
    const btn = document.getElementById('svGenerateBtn');
    const customTopic = document.getElementById('svCustomTopic')?.value?.trim();
    if (!svCurrentTopicId && !customTopic) {
        showToast('Select or enter a topic first', 'warning'); return;
    }
    btn.disabled = true;
    btn.innerHTML = '<i class="fas fa-spinner fa-spin me-2"></i>Writing…';
    const platform = document.getElementById('svPlatform')?.value || 'linkedin';
    const contentType = document.getElementById('svContentType')?.value || 'article';
    const tone = document.getElementById('svTone')?.value || 'thought_leader';
    const altitude = document.getElementById('svAltitude')?.value || document.getElementById('svTopicAltitude')?.value || null;
    try {
        const r = await fetch(`${API_BASE_URL}/social/content/generate`, {
            method: 'POST',
            headers: { 'Authorization': `Bearer ${authToken}`, 'Content-Type': 'application/json' },
            body: JSON.stringify({
                topic_id: svCurrentTopicId || null,
                custom_topic: customTopic || null,
                content_type: contentType,
                platform,
                tone,
                altitude: altitude || null,
            })
        });
        if (!r.ok) { const e = await r.json().catch(() => ({})); throw new Error(e.detail || 'Generation failed'); }
        const piece = await r.json();
        populateSocialEditor(piece);
        showToast('Content generated with 3-Tier Recruiter SEO keywords!', 'success');
    } catch (e) { showToast(e.message, 'danger'); }
    finally { btn.disabled = false; btn.innerHTML = '<i class="fas fa-brain me-2"></i>Generate with AI'; }
}

function populateSocialEditor(piece) {
    svCurrentPieceId = piece.id;
    svActiveHookText = null;
    document.getElementById('svEditorTitle').value = piece.title || '';
    document.getElementById('svEditorBody').value = piece.body || '';
    document.getElementById('svHookAText').textContent = piece.hook_a || '(no hook A)';
    document.getElementById('svHookBText').textContent = piece.hook_b || '(no hook B)';
    const sb = document.getElementById('svAiScoreBadge');
    if (piece.ai_score) { sb.textContent = `AI Score: ${piece.ai_score}/10`; sb.style.display = 'inline'; }
    const wb = document.getElementById('svWordCountBadge');
    if (piece.word_count) wb.textContent = `${piece.word_count} words`;
    const rb = document.getElementById('svReadTimeBadge');
    if (piece.estimated_read_minutes) rb.textContent = `~${piece.estimated_read_minutes} min read`;
    const hc = document.getElementById('svHashtagsContainer');
    hc.innerHTML = '';
    (piece.hashtags || []).forEach(tag => addHashtagChip(tag));
    const fb = document.getElementById('svAiFeedback');
    if (piece.ai_feedback) { fb.textContent = '💡 ' + piece.ai_feedback; fb.style.display = 'block'; }
    document.getElementById('svHookA').classList.remove('border-primary', 'bg-light');
    document.getElementById('svHookB').classList.remove('border-primary', 'bg-light');
    const artPub = document.getElementById('svArticlePublishSection');
    if (artPub) artPub.classList.add('d-none');
    renderPublishTargets('svArticlePublishTargets', 'svArticlePublishSection', piece.content_type || 'article');
    const ep = document.getElementById('svEditorPanel');
    if (ep) { ep.style.removeProperty('display'); ep.scrollIntoView({ behavior: 'smooth', block: 'start' }); }
}

function selectHook(variant) {
    const hookAEl = document.getElementById('svHookA');
    const hookBEl = document.getElementById('svHookB');
    hookAEl.classList.remove('border-primary', 'bg-light');
    hookBEl.classList.remove('border-primary', 'bg-light');

    const hookA = (document.getElementById('svHookAText')?.textContent || '').trim();
    const hookB = (document.getElementById('svHookBText')?.textContent || '').trim();
    const chosen = variant === 'a' ? hookA : hookB;
    if (!chosen || chosen.startsWith('(no hook')) return;

    (variant === 'a' ? hookAEl : hookBEl).classList.add('border-primary', 'bg-light');
    const bodyEl = document.getElementById('svEditorBody');
    let currentBody = bodyEl.value || '';

    // Cleanly strip any previously applied hook so hooks never stack on top of each other
    if (svActiveHookText && currentBody.startsWith(svActiveHookText)) {
        currentBody = currentBody.slice(svActiveHookText.length).replace(/^\s+/, '');
    } else if (hookA && currentBody.startsWith(hookA)) {
        currentBody = currentBody.slice(hookA.length).replace(/^\s+/, '');
    } else if (hookB && currentBody.startsWith(hookB)) {
        currentBody = currentBody.slice(hookB.length).replace(/^\s+/, '');
    }

    bodyEl.value = chosen + '\n\n' + currentBody;
    svActiveHookText = chosen;
    showToast(`Opening Hook ${variant.toUpperCase()} applied`, 'success');
}

async function repurposeCurrentArticle() {
    if (!svCurrentPieceId) {
        showToast('Generate or open an article first', 'warning');
        return;
    }
    const btn = document.getElementById('svRepurposeBtn');
    if (btn) {
        btn.disabled = true;
        btn.innerHTML = '<i class="fas fa-spinner fa-spin me-1"></i>Multiplying into 3 Posts…';
    }
    try {
        await saveSocialDraft(true);
        const r = await fetch(`${API_BASE_URL}/social/content/${svCurrentPieceId}/repurpose?auto_schedule=true`, {
            method: 'POST',
            headers: { 'Authorization': `Bearer ${authToken}` }
        });
        const data = await r.json().catch(() => ({}));
        if (!r.ok) throw new Error(data.detail || 'Repurposing failed');
        showToast(`✓ Created & scheduled ${data.created_count || 3} LinkedIn Posts on your Content Calendar!`, 'success');
    } catch (e) {
        showToast(e.message, 'danger');
    } finally {
        if (btn) {
            btn.disabled = false;
            btn.innerHTML = '<i class="fas fa-clone me-1"></i>Multiply into 3 LinkedIn Posts';
        }
    }
}

async function runWeeklyAutopilotCampaign() {
    if (!authToken) {
        showToast('Please log in first', 'warning');
        return;
    }
    const altitude = document.getElementById('svTopicAltitude')?.value || document.getElementById('svAltitude')?.value || null;
    const btn = document.getElementById('svAutopilotBtn');
    if (btn) {
        btn.disabled = true;
        btn.innerHTML = '<i class="fas fa-spinner fa-spin me-1"></i>Running Weekly PR Autopilot…';
    }
    showToast('Running 1-Click Weekly Executive PR Autopilot: generating 1 Flagship Article + 3 LinkedIn Posts & scheduling onto Tue/Wed/Thu…', 'info');
    try {
        const r = await fetch(`${API_BASE_URL}/social/campaign/autopilot`, {
            method: 'POST',
            headers: { 'Authorization': `Bearer ${authToken}`, 'Content-Type': 'application/json' },
            body: JSON.stringify({ altitude: altitude || null, auto_schedule: true })
        });
        const data = await r.json().catch(() => ({}));
        if (!r.ok) throw new Error(data.detail || 'Weekly Autopilot campaign failed');

        showToast(`✓ Weekly Autopilot Ready! 1 Article + ${(data.linkedin_posts || []).length} Posts scheduled.`, 'success');

        if (typeof Swal !== 'undefined') {
            const postsList = (data.linkedin_posts || []).map(p => `
                <li class="mb-2">
                  <strong>${p.title}</strong>
                  <span class="badge bg-primary ms-1">${p.scheduled_at ? new Date(p.scheduled_at).toLocaleString() : 'Scheduled'}</span>
                </li>
            `).join('');
            Swal.fire({
                title: '🚀 Weekly Executive PR Campaign Scheduled!',
                width: '680px',
                html: `
                  <div class="text-start small">
                    <div class="mb-2">
                      <span class="badge bg-dark me-1">${data.seniority_label || data.seniority_tier}</span>
                      <span class="text-muted">Theme: <strong>${data.campaign_theme}</strong></span>
                    </div>
                    <div class="p-2 rounded bg-light border mb-3">
                      <div class="fw-bold text-primary mb-1"><i class="fas fa-newspaper me-1"></i>Flagship Article</div>
                      <div>${data.flagship_article?.title || '—'}</div>
                    </div>
                    <div class="fw-bold text-muted text-uppercase extra-small mb-1">3 Repurposed LinkedIn Posts (Auto-Scheduled Tue/Wed/Thu 08:30)</div>
                    <ol class="ps-3 mb-0">${postsList}</ol>
                  </div>
                `,
                confirmButtonText: 'View Content Calendar',
                showCancelButton: true,
                cancelButtonText: 'Open Flagship Article',
                confirmButtonColor: '#0077b5',
            }).then(res => {
                if (res.isConfirmed) {
                    showSocialPanel('sv-calendar', document.querySelector('[data-panel="sv-calendar"]'));
                } else if (data.flagship_article) {
                    showSocialPanel('sv-article', document.querySelector('[data-panel="sv-article"]'));
                    populateSocialEditor(data.flagship_article);
                }
            });
        } else {
            showSocialPanel('sv-calendar', document.querySelector('[data-panel="sv-calendar"]'));
        }
    } catch (e) {
        showToast(e.message, 'danger');
    } finally {
        if (btn) {
            btn.disabled = false;
            btn.innerHTML = '<i class="fas fa-rocket me-1"></i>1-Click Weekly PR Autopilot';
        }
    }
}

// ── Hashtags ──────────────────────────────────────────────────────────────

function addHashtagChip(tag) {
    const container = document.getElementById('svHashtagsContainer');
    if (!container) return;
    const clean = String(tag || '').replace(/^#/, '').trim();
    if (!clean) return;
    const chip = document.createElement('span');
    chip.className = 'badge bg-primary rounded-pill d-flex align-items-center gap-1';
    chip.innerHTML = `#${clean} <i class="fas fa-times" style="cursor:pointer;font-size:0.65rem;" onclick="this.parentElement.remove()"></i>`;
    container.appendChild(chip);
}

function addHashtag() {
    const input = document.getElementById('svHashtagInput');
    const val = input?.value?.trim();
    if (!val) return;
    addHashtagChip(val);
    input.value = '';
}

function getHashtags() {
    return Array.from(document.querySelectorAll('#svHashtagsContainer .badge'))
        .map(b => b.textContent.replace('×', '').trim().replace(/^#/, ''))
        .filter(Boolean);
}

function getPostHashtags() {
    return Array.from(document.querySelectorAll('#svPostHashtags .badge'))
        .map(b => b.textContent.replace('×', '').trim().replace(/^#/, ''))
        .filter(Boolean);
}

// ── Save / copy / schedule / publish ─────────────────────────────────────

async function saveSocialDraft(silent = false) {
    if (!svCurrentPieceId) { if (!silent) showToast('Nothing to save', 'warning'); return; }
    const r = await fetch(`${API_BASE_URL}/social/content/${svCurrentPieceId}`, {
        method: 'PUT',
        headers: { 'Authorization': `Bearer ${authToken}`, 'Content-Type': 'application/json' },
        body: JSON.stringify({
            title: document.getElementById('svEditorTitle')?.value,
            body: document.getElementById('svEditorBody')?.value,
            hashtags: getHashtags(),
            status: 'draft',
        })
    });
    if (!silent) {
        if (r.ok) showToast('Draft saved!', 'success'); else showToast('Save failed', 'danger');
    }
}

function copySocialContent() {
    const title = document.getElementById('svEditorTitle')?.value || '';
    const body = document.getElementById('svEditorBody')?.value || '';
    const tags = getHashtags().map(t => '#' + t).join(' ');
    navigator.clipboard.writeText([title, body, tags].filter(Boolean).join('\n\n'))
        .then(() => showToast('Copied with hashtags!', 'success'))
        .catch(() => showToast('Copy failed — select text manually', 'warning'));
}

function scheduleSocialContent() {
    if (!svCurrentPieceId) { showToast('Save draft first', 'warning'); return; }
    svSchedulingPieceId = svCurrentPieceId;
    new bootstrap.Modal(document.getElementById('svScheduleModal')).show();
}

async function confirmSchedule() {
    const dt = document.getElementById('svScheduleDateTime')?.value;
    if (!dt || !svSchedulingPieceId) return;
    await fetch(`${API_BASE_URL}/social/content/${svSchedulingPieceId}`, {
        method: 'PUT',
        headers: { 'Authorization': `Bearer ${authToken}`, 'Content-Type': 'application/json' },
        body: JSON.stringify({ status: 'scheduled', scheduled_at: dt })
    });
    bootstrap.Modal.getInstance(document.getElementById('svScheduleModal'))?.hide();
    showToast('Content scheduled! Background scheduler will auto-publish when due.', 'success');
}

async function markSocialPublished() {
    if (!svCurrentPieceId) { showToast('Nothing to mark', 'warning'); return; }
    const url = prompt('Paste the published URL (optional):') || '';
    const r = await fetch(`${API_BASE_URL}/social/content/${svCurrentPieceId}`, {
        method: 'PUT',
        headers: { 'Authorization': `Bearer ${authToken}`, 'Content-Type': 'application/json' },
        body: JSON.stringify({ status: 'published', published_at: new Date().toISOString(), published_url: url || null })
    });
    if (r.ok) { showToast('Marked as published!', 'success'); loadVisibilityScore(); }
}

function discardSocialDraft() {
    if (!svCurrentPieceId || !confirm('Discard this draft?')) return;
    fetch(`${API_BASE_URL}/social/content/${svCurrentPieceId}`, {
        method: 'DELETE', headers: { 'Authorization': `Bearer ${authToken}` }
    }).then(r => {
        if (r.ok) {
            svCurrentPieceId = null;
            document.getElementById('svEditorPanel').style.display = 'none';
            showToast('Draft discarded', 'secondary');
        }
    });
}

// ── Post Composer ─────────────────────────────────────────────────────────

async function generatePost() {
    const btn = document.getElementById('svPostGenerateBtn');
    const bodyEl = document.getElementById('svPostBody');
    const topic = document.getElementById('svPostTopic')?.value?.trim();
    if (!topic) { showToast('Enter or select a topic first', 'warning'); return; }
    if (!authToken) { showToast('Please log in first', 'danger'); return; }
    btn.disabled = true;
    btn.innerHTML = '<i class="fas fa-spinner fa-spin me-2"></i>Writing…';
    if (bodyEl) bodyEl.placeholder = 'Generating your post…';
    const platform = document.getElementById('svPostPlatform')?.value || 'linkedin';
    const tone = document.getElementById('svPostTone')?.value || 'thought_leader';
    const altitude = document.getElementById('svPostAltitude')?.value || null;
    try {
        const r = await fetch(`${API_BASE_URL}/social/content/generate`, {
            method: 'POST',
            headers: { 'Authorization': `Bearer ${authToken}`, 'Content-Type': 'application/json' },
            body: JSON.stringify({ custom_topic: topic, content_type: 'post', platform, tone, altitude })
        });
        if (!r.ok) {
            const errData = await r.json().catch(() => ({}));
            throw new Error(errData.detail || `Server error ${r.status}`);
        }
        const piece = await r.json();
        if (piece.error) throw new Error(piece.error);
        svPostPieceId = piece.id;
        if (bodyEl) {
            bodyEl.value = piece.body || '';
            bodyEl.placeholder = 'Your post will appear here…';
        }
        updatePostCharCount();
        document.getElementById('svPostHashtags').innerHTML = (piece.hashtags || []).map(t =>
            `<span class="badge bg-primary me-1">#${String(t).replace(/^#/, '')}</span>`
        ).join('');
        const sb = document.getElementById('svPostScoreBadge');
        if (piece.ai_score) { sb.textContent = `${piece.ai_score}/10`; sb.style.removeProperty('display'); }
        renderPublishTargets('svPostPublishTargets', 'svPostPublishSection', piece.content_type || 'post');
        showToast('Post generated!', 'success');
    } catch (e) {
        console.error('[generatePost] error:', e);
        if (bodyEl) bodyEl.placeholder = '⚠ ' + e.message + ' — check console or try again';
        showToast(e.message, 'danger');
    }
    finally { btn.disabled = false; btn.innerHTML = '<i class="fas fa-brain me-2"></i>Generate Post'; }
}

function updatePostCharCount() {
    const body = document.getElementById('svPostBody')?.value || '';
    const el = document.getElementById('svPostCharCount');
    if (el) el.textContent = `${body.length} chars`;
}

async function savePostDraft(silent = false) {
    if (!svPostPieceId) { if (!silent) showToast('Generate a post first', 'warning'); return; }
    const titleVal = document.getElementById('svPostTopic')?.value?.trim() || undefined;
    const r = await fetch(`${API_BASE_URL}/social/content/${svPostPieceId}`, {
        method: 'PUT',
        headers: { 'Authorization': `Bearer ${authToken}`, 'Content-Type': 'application/json' },
        body: JSON.stringify({
            title: titleVal,
            body: document.getElementById('svPostBody')?.value,
            hashtags: getPostHashtags(),
            status: 'draft',
        })
    });
    if (!silent && r.ok) showToast('Post saved!', 'success');
}

function copyPostContent() {
    const body = document.getElementById('svPostBody')?.value?.trim() || '';
    const tags = getPostHashtags().map(t => '#' + t).join(' ');
    const full = [body, tags].filter(Boolean).join('\n\n');
    navigator.clipboard.writeText(full)
        .then(() => showToast('Copied post & hashtags!', 'success'))
        .catch(() => showToast('Copy failed', 'warning'));
}

function schedulePost() {
    if (!svPostPieceId) { showToast('Save post first', 'warning'); return; }
    svSchedulingPieceId = svPostPieceId;
    new bootstrap.Modal(document.getElementById('svScheduleModal')).show();
}

async function markPostPublished() {
    if (!svPostPieceId) return;
    const url = prompt('Paste the published URL (optional):') || '';
    await fetch(`${API_BASE_URL}/social/content/${svPostPieceId}`, {
        method: 'PUT',
        headers: { 'Authorization': `Bearer ${authToken}`, 'Content-Type': 'application/json' },
        body: JSON.stringify({ status: 'published', published_at: new Date().toISOString(), published_url: url || null })
    });
    showToast('Marked as published!', 'success');
}

// ── Content Library ───────────────────────────────────────────────────────

async function loadContentLibrary() {
    const el = document.getElementById('svLibraryContent');
    if (!el || !authToken) return;
    el.innerHTML = '<div class="text-center py-4 text-muted"><i class="fas fa-spinner fa-spin me-2"></i>Loading…</div>';
    const status = document.getElementById('svLibraryFilter')?.value || '';
    const platform = document.getElementById('svLibraryPlatform')?.value || '';
    const params = new URLSearchParams();
    if (status) params.set('status', status);
    if (platform) params.set('platform', platform);
    try {
        const r = await fetch(`${API_BASE_URL}/social/content?${params}`, { headers: { 'Authorization': `Bearer ${authToken}` } });
        if (!r.ok) throw new Error('Could not load content');
        const { content } = await r.json();
        if (!content.length) {
            el.innerHTML = '<div class="text-center py-5 text-muted"><i class="fas fa-layer-group fa-3x mb-3 d-block"></i>No content yet — run the 1-Click Weekly PR Autopilot or write an article!</div>';
            return;
        }
        const SC = { draft: 'secondary', approved: 'info', scheduled: 'primary', published: 'success' };
        el.innerHTML = '<div class="row g-3">' + content.map(p => `
            <div class="col-12"><div class="card border-0 shadow-sm"><div class="card-body py-3">
              <div class="d-flex justify-content-between align-items-start">
                <div class="flex-grow-1 me-3">
                  <div class="fw-semibold">${p.title}</div>
                  <div class="small text-muted mt-1">
                    <span class="badge bg-${SC[p.status] || 'secondary'} me-2">${p.status}</span>
                    <span class="badge bg-light text-dark border me-2">${p.platform}</span>
                    <span class="badge bg-light text-dark border me-2">${p.content_type}</span>
                    ${p.seniority_tier ? `<span class="badge bg-dark me-2">${p.seniority_tier}</span>` : ''}
                    ${p.word_count ? `<span class="text-muted">${p.word_count}w</span>` : ''}
                    ${p.ai_score ? `<span class="ms-2 text-success">★ ${p.ai_score}/10</span>` : ''}
                    ${p.scheduled_at ? `<span class="ms-2"><i class="fas fa-clock me-1"></i>${new Date(p.scheduled_at).toLocaleString()}</span>` : ''}
                    ${p.published_url ? `<a href="${p.published_url}" target="_blank" class="ms-2 text-primary small"><i class="fas fa-external-link-alt me-1"></i>View Live</a>` : ''}
                  </div>
                </div>
                <div class="d-flex gap-2">
                  ${p.platform === 'linkedin' && p.status !== 'published' ? `
                    <button class="btn btn-sm btn-primary" title="Auto-Post to LinkedIn Now" onclick="autoPostPieceNow(${p.id})">
                      <i class="fas fa-robot me-1"></i>Post Now
                    </button>` : ''}
                  ${p.content_type === 'article' ? `
                    <button class="btn btn-sm btn-outline-info" title="Multiply into 3 LinkedIn Posts" onclick="repurposeLibraryArticle(${p.id})">
                      <i class="fas fa-clone"></i>
                    </button>` : ''}
                  <button class="btn btn-sm btn-outline-primary" title="Edit" onclick="openContentEditor(${p.id})"><i class="fas fa-edit"></i></button>
                  <button class="btn btn-sm btn-outline-secondary" title="Copy" onclick="copyLibraryContent(${p.id})"><i class="fas fa-copy"></i></button>
                  <button class="btn btn-sm btn-outline-danger" title="Delete" onclick="deleteLibraryContent(${p.id})"><i class="fas fa-trash"></i></button>
                </div>
              </div>
              ${p.body ? `<div class="small text-muted mt-2 border-top pt-2" style="max-height:55px;overflow:hidden;">${p.body.substring(0, 220)}…</div>` : ''}
            </div></div></div>`).join('') + '</div>';
    } catch (e) { el.innerHTML = `<div class="alert alert-warning">${e.message}</div>`; }
}

async function repurposeLibraryArticle(pieceId) {
    showToast('Multiplying article into 3 LinkedIn Posts & scheduling…', 'info');
    try {
        const r = await fetch(`${API_BASE_URL}/social/content/${pieceId}/repurpose?auto_schedule=true`, {
            method: 'POST',
            headers: { 'Authorization': `Bearer ${authToken}` }
        });
        const data = await r.json().catch(() => ({}));
        if (!r.ok) throw new Error(data.detail || 'Repurpose failed');
        showToast(`✓ Created & scheduled ${data.created_count || 3} LinkedIn Posts!`, 'success');
        loadContentLibrary();
    } catch (e) {
        showToast(e.message, 'danger');
    }
}

async function openContentEditor(pieceId) {
    const r = await fetch(`${API_BASE_URL}/social/content/${pieceId}`, { headers: { 'Authorization': `Bearer ${authToken}` } });
    if (!r.ok) { showToast('Could not load content', 'danger'); return; }
    const piece = await r.json();
    showSocialPanel('sv-article', document.querySelector('[data-panel="sv-article"]'));
    const fp = document.getElementById('svFormatPanel');
    if (fp) fp.style.removeProperty('display');
    populateSocialEditor(piece);
}

async function copyLibraryContent(pieceId) {
    const r = await fetch(`${API_BASE_URL}/social/content/${pieceId}`, { headers: { 'Authorization': `Bearer ${authToken}` } });
    if (!r.ok) return;
    const p = await r.json();
    navigator.clipboard.writeText(`${p.title}\n\n${p.body || ''}\n\n${(p.hashtags || []).map(t => '#' + t).join(' ')}`)
        .then(() => showToast('Copied!', 'success'));
}

async function deleteLibraryContent(pieceId) {
    if (!confirm('Delete this content piece?')) return;
    const r = await fetch(`${API_BASE_URL}/social/content/${pieceId}`, { method: 'DELETE', headers: { 'Authorization': `Bearer ${authToken}` } });
    if (r.ok) { showToast('Deleted', 'secondary'); loadContentLibrary(); }
}

// ── Content Calendar ──────────────────────────────────────────────────────

async function loadContentCalendar() {
    const el = document.getElementById('svCalendarContent');
    if (!el || !authToken) return;
    try {
        const r = await fetch(`${API_BASE_URL}/social/content`, { headers: { 'Authorization': `Bearer ${authToken}` } });
        if (!r.ok) throw new Error('Could not load content');
        const { content } = await r.json();
        const items = content.filter(p => p.scheduled_at || p.status === 'published');
        if (!items.length) {
            el.innerHTML = `
              <div class="text-center py-5 text-muted">
                <i class="fas fa-calendar-alt fa-3x mb-3 d-block"></i>
                No scheduled content yet.<br>
                <button class="btn btn-primary btn-sm mt-3" onclick="runWeeklyAutopilotCampaign()">
                  <i class="fas fa-rocket me-1"></i>Generate &amp; Schedule 1-Click Weekly Campaign
                </button>
              </div>`;
            return;
        }
        const SC = { draft: '#6c757d', approved: '#0dcaf0', scheduled: '#0d6efd', published: '#198754' };
        el.innerHTML = '<div class="list-group">' + items
            .sort((a, b) => new Date(a.scheduled_at || a.published_at || a.created_at) - new Date(b.scheduled_at || b.published_at || b.created_at))
            .map(p => {
                const dt = p.scheduled_at || p.published_at;
                const d = dt ? new Date(dt) : null;
                const dateStr = d ? d.toLocaleDateString('en-GB', { day: 'numeric', month: 'short', year: 'numeric' }) : '—';
                const timeStr = d ? d.toLocaleTimeString('en-GB', { hour: '2-digit', minute: '2-digit' }) : '';
                return `<div class="list-group-item border-0 shadow-sm mb-2 rounded-2 d-flex gap-3 align-items-center">
                  <div class="text-center" style="min-width:65px;">
                    <div class="fw-bold fs-5" style="color:${SC[p.status] || '#6c757d'}">${dateStr.split(' ')[0]}</div>
                    <div class="small text-muted">${dateStr.split(' ').slice(1).join(' ')}</div>
                    <div class="small text-muted">${timeStr}</div>
                  </div>
                  <div class="flex-grow-1">
                    <div class="fw-semibold">${p.title}</div>
                    <div class="small text-muted">
                      <span class="badge me-1" style="background:${SC[p.status] || '#6c757d'}">${p.status}</span>
                      ${p.platform} · ${p.content_type}
                      ${p.seniority_tier ? `<span class="badge bg-dark ms-1">${p.seniority_tier}</span>` : ''}
                      ${p.published_url ? `<a href="${p.published_url}" target="_blank" class="ms-2"><i class="fas fa-external-link-alt"></i> View</a>` : ''}
                    </div>
                  </div>
                  <div class="d-flex gap-2">
                    ${p.platform === 'linkedin' && p.status !== 'published' ? `
                      <button class="btn btn-sm btn-primary" onclick="autoPostPieceNow(${p.id})" title="Publish to LinkedIn right now">
                        <i class="fas fa-robot me-1"></i>Post Now
                      </button>` : ''}
                    <button class="btn btn-sm btn-outline-primary" onclick="openContentEditor(${p.id})"><i class="fas fa-edit"></i></button>
                  </div>
                </div>`;
            }).join('') + '</div>';
    } catch (e) { el.innerHTML = `<div class="alert alert-warning">${e.message}</div>`; }
}

// ── LinkedIn Profile Audit (3-Tier Standard Ontology & Market Alignment) ──

async function openLinkedInAudit() {
    if (!authToken) {
        showToast('Please log in first to run your LinkedIn Profile Audit.', 'warning');
        return;
    }
    showToast('Running 3-Tier Standard LinkedIn Profile Audit against Swiss Market Demand…', 'info');
    try {
        const res = await fetch(`${API_BASE_URL}/social/linkedin/audit`, {
            method: 'POST',
            headers: { 'Authorization': `Bearer ${authToken}` }
        });
        if (!res.ok) {
            const err = await res.json().catch(() => ({}));
            throw new Error(err.detail || `Audit failed (${res.status})`);
        }
        const data = await res.json();
        const audit = data.audit;
        if (!audit) throw new Error('No audit data returned');

        // Refresh Visibility Score panel if open
        if (!document.getElementById('sv-score')?.classList.contains('d-none')) {
            loadVisibilityScore();
        }

        const gapsHtml = (audit.gaps || []).map(g => `
            <li class="mb-2">
                <strong>${g.capability}</strong> <span class="badge bg-secondary">${g.pillar}</span>
                <span class="badge bg-warning text-dark ms-1">${g.market_demand_pct}% Market Demand</span>
                <div class="text-muted extra-small">Keywords: ${(g.sample_keywords || []).join(', ')}</div>
            </li>
        `).join('') || '<li class="text-success">All top 10 Swiss Executive IT capabilities are covered in your profile!</li>';

        const actionsHtml = (audit.action_items || []).map(a => `<li class="mb-1">${a}</li>`).join('');

        if (typeof Swal !== 'undefined') {
            Swal.fire({
                title: 'LinkedIn 3-Tier Standard Profile Audit',
                width: '720px',
                html: `
                    <div class="text-start" style="font-size: 0.9rem;">
                        <div class="row g-2 mb-3 text-center">
                            <div class="col-4">
                                <div class="p-2 border rounded bg-light">
                                    <div class="extra-small text-muted text-uppercase fw-bold">Overall Score</div>
                                    <div class="fs-4 fw-bold text-primary">${audit.overall_score}/100</div>
                                </div>
                            </div>
                            <div class="col-4">
                                <div class="p-2 border rounded bg-light">
                                    <div class="extra-small text-muted text-uppercase fw-bold">Completeness</div>
                                    <div class="fs-4 fw-bold text-success">${audit.completeness_score}/100</div>
                                </div>
                            </div>
                            <div class="col-4">
                                <div class="p-2 border rounded bg-light">
                                    <div class="extra-small text-muted text-uppercase fw-bold">Recruiter Visibility</div>
                                    <div class="fs-4 fw-bold text-info">${audit.visibility_score}/100</div>
                                </div>
                            </div>
                        </div>
                        <div class="mb-3 p-3 rounded" style="background:#f0f7ff; border-left:4px solid #0077b5;">
                            <div class="extra-small text-uppercase fw-bold text-muted mb-1">Current Target Headline</div>
                            <div class="small mb-2">${audit.headline_current || '—'}</div>
                            <div class="extra-small text-uppercase fw-bold text-primary mb-1">Suggested 3-Tier Standard Headline</div>
                            <div class="fw-bold text-dark small">${audit.headline_suggested || '—'}</div>
                        </div>
                        <h6 class="fw-bold text-uppercase small text-muted mb-2">Market Capability Gaps (Top Swiss Executive Demand)</h6>
                        <ul class="small ps-3 mb-3">${gapsHtml}</ul>
                        <h6 class="fw-bold text-uppercase small text-muted mb-2">Recommended Action Items</h6>
                        <ol class="small ps-3 mb-0">${actionsHtml}</ol>
                    </div>
                `,
                confirmButtonText: 'Copy Suggested Headline',
                showCancelButton: true,
                cancelButtonText: 'Close',
                confirmButtonColor: '#0077b5'
            }).then(result => {
                if (result.isConfirmed && audit.headline_suggested) {
                    navigator.clipboard.writeText(audit.headline_suggested);
                    showToast('Suggested LinkedIn headline copied to clipboard!', 'success');
                }
            });
        } else {
            alert(`LinkedIn Audit Score: ${audit.overall_score}/100\n\nSuggested Headline:\n${audit.headline_suggested}`);
        }
    } catch (e) {
        showToast('LinkedIn Audit error: ' + e.message, 'danger');
    }
}

// ── Window exports ────────────────────────────────────────────────────────

window.loadSocialVisibility       = loadSocialVisibility;
window.showSocialPanel            = showSocialPanel;
window.loadPlatformSetup          = loadPlatformSetup;
window.savePlatformConfig         = savePlatformConfig;
window.togglePlatformCard         = togglePlatformCard;
window.copyAndOpenPlatform        = copyAndOpenPlatform;
window.autoPostToPlatform         = autoPostToPlatform;
window.autoPostPieceNow           = autoPostPieceNow;
window.renderPublishTargets       = renderPublishTargets;
window.loadSavedTopics            = loadSavedTopics;
window.suggestTopics              = suggestTopics;
window.useCustomTopic             = useCustomTopic;
window.selectTopic                = selectTopic;
window.generateSocialContent      = generateSocialContent;
window.repurposeCurrentArticle    = repurposeCurrentArticle;
window.repurposeLibraryArticle    = repurposeLibraryArticle;
window.runWeeklyAutopilotCampaign = runWeeklyAutopilotCampaign;
window.writePostForGap            = writePostForGap;
window.selectHook                 = selectHook;
window.addHashtag                 = addHashtag;
window.saveSocialDraft            = saveSocialDraft;
window.copySocialContent          = copySocialContent;
window.scheduleSocialContent      = scheduleSocialContent;
window.confirmSchedule            = confirmSchedule;
window.markSocialPublished        = markSocialPublished;
window.discardSocialDraft         = discardSocialDraft;
window.generatePost               = generatePost;
window.updatePostCharCount        = updatePostCharCount;
window.savePostDraft              = savePostDraft;
window.copyPostContent            = copyPostContent;
window.schedulePost               = schedulePost;
window.markPostPublished          = markPostPublished;
window.loadContentLibrary         = loadContentLibrary;
window.openContentEditor          = openContentEditor;
window.copyLibraryContent         = copyLibraryContent;
window.deleteLibraryContent       = deleteLibraryContent;
window.loadContentCalendar        = loadContentCalendar;
window.openLinkedInAudit          = openLinkedInAudit;
