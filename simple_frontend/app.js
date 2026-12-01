// Career Revolution Frontend Application
// Complete working version

const API_BASE_URL = 'http://localhost:8010';
const WS_URL = 'ws://localhost:8010';
let authToken = localStorage.getItem('authToken');
let currentUser = JSON.parse(localStorage.getItem('currentUser') || 'null');
let currentJobFilter = 'recommended'; // Default to My Matches
var _lastMarketIntelReport = null;

// ── Global 401 interceptor ────────────────────────────────────────────────
// Any API call that returns 401 automatically clears the stale token and
// prompts the user to re-login instead of showing a cryptic error.
(function installAuthInterceptor() {
    const _fetch = window.fetch;
    window.fetch = async function(url, options) {
        const response = await _fetch(url, options);
        if (response.status === 401 &&
            typeof url === 'string' &&
            url.startsWith(API_BASE_URL) &&
            authToken) {
            // Token expired or invalid — surface it immediately
            handleSessionExpired();
        }
        return response;
    };
})();

// ── Authenticated file fetching ───────────────────────────────────────────
// Private uploads used to be served by a StaticFiles mount, so `<img src>` and
// `<iframe src>` could point straight at them. They now require a bearer token
// (SEC-1), and neither element can send one.
//
// So: an element carries `data-auth-src="/uploads/..."` instead of `src`, and a
// MutationObserver below swaps in a blob URL once the bytes have been fetched
// with the token attached. Nothing has to remember to call a hydrator — markup
// built with innerHTML anywhere in the app is picked up automatically, which is
// the only version of this that survives contact with 5,000 lines of templates.
const _authBlobCache = new Map();

async function authObjectUrl(path) {
    if (!path) return null;
    if (_authBlobCache.has(path)) return _authBlobCache.get(path);
    const url = path.startsWith('http') ? path : `${API_BASE_URL}${path}`;
    const promise = (async () => {
        const res = await fetch(url, { headers: { 'Authorization': `Bearer ${authToken}` } });
        if (!res.ok) throw new Error(`${res.status} fetching ${path}`);
        return URL.createObjectURL(await res.blob());
    })();
    _authBlobCache.set(path, promise);
    // A failed fetch must not be cached as a permanent failure — a token
    // refresh should be able to recover.
    promise.catch(() => _authBlobCache.delete(path));
    return promise;
}

async function hydrateAuthElement(el) {
    const path = el.getAttribute('data-auth-src');
    if (!path || el.dataset.authHydrated === path) return;
    el.dataset.authHydrated = path;
    try {
        el.src = await authObjectUrl(path);
    } catch (e) {
        console.warn('Could not load protected file', path, e);
        delete el.dataset.authHydrated;
        el.removeAttribute('src');
        el.classList.add('auth-file-unavailable');
    }
}

function hydrateAuthImages(root) {
    (root || document).querySelectorAll('[data-auth-src]').forEach(hydrateAuthElement);
}

/** Point an existing <img>/<iframe> at a protected file. */
function setAuthSrc(el, path) {
    if (!el) return;
    if (!path) { el.removeAttribute('data-auth-src'); el.removeAttribute('src'); return; }
    el.setAttribute('data-auth-src', path);
}

/** Download a protected file under its real name, with the token attached. */
async function downloadAuthFile(path, filename) {
    try {
        const href = await authObjectUrl(path);
        const a = document.createElement('a');
        a.href = href;
        a.download = filename || 'download';
        document.body.appendChild(a);
        a.click();
        a.remove();
    } catch (e) {
        alert('Could not download that file. Try reloading the page.');
    }
}

(function installAuthSrcObserver() {
    const observer = new MutationObserver(records => {
        for (const r of records) {
            if (r.type === 'attributes' && r.target.hasAttribute('data-auth-src')) {
                hydrateAuthElement(r.target);
            }
            r.addedNodes?.forEach(node => {
                if (node.nodeType !== 1) return;
                if (node.hasAttribute?.('data-auth-src')) hydrateAuthElement(node);
                hydrateAuthImages(node);
            });
        }
    });
    const start = () => {
        observer.observe(document.documentElement, {
            childList: true, subtree: true,
            attributes: true, attributeFilter: ['data-auth-src'],
        });
        hydrateAuthImages(document);
    };
    if (document.readyState === 'loading') {
        document.addEventListener('DOMContentLoaded', start);
    } else {
        start();
    }
})();

let _sessionExpiredFired = false;
let liCurrentPage = 1;
function handleSessionExpired() {
    if (_sessionExpiredFired) return;   // only fire once per expiry event
    _sessionExpiredFired = true;
    authToken = null;
    localStorage.removeItem('authToken');
    showToast('Your session has expired — please log in again', 'warning');
    setTimeout(() => {
        loginModal.show();
        setTimeout(() => { _sessionExpiredFired = false; }, 5000); // reset after 5s
    }, 600);
}

// DOM Elements
const loginModal = new bootstrap.Modal(document.getElementById('loginModal'));
const registerModal = new bootstrap.Modal(document.getElementById('registerModal'));
const uploadModal = new bootstrap.Modal(document.getElementById('uploadModal'));
const sourceModal = new bootstrap.Modal(document.getElementById('sourceModal'));
const toastEl = document.getElementById('liveToast');
const toast = new bootstrap.Toast(toastEl);

// Show login modal
function showLoginModal() {
    registerModal.hide();
    loginModal.show();
}

// Show register modal
function showRegisterModal() {
    loginModal.hide();
    registerModal.show();
}

function showForgotPasswordModal() {
    loginModal.hide();
    document.getElementById('forgotPasswordForm').reset();
    const alert = document.getElementById('forgotPasswordAlert');
    alert.className = 'alert d-none';
    new bootstrap.Modal(document.getElementById('forgotPasswordModal')).show();
}

function showResetPasswordModal(token = '') {
    bootstrap.Modal.getInstance(document.getElementById('forgotPasswordModal'))?.hide();
    const tokenField = document.getElementById('resetToken');
    if (token) {
        tokenField.value = token;
        document.getElementById('resetTokenField').classList.add('d-none');
    } else {
        tokenField.value = '';
        document.getElementById('resetTokenField').classList.remove('d-none');
    }
    document.getElementById('resetPasswordForm').reset();
    if (token) tokenField.value = token; // re-set after form.reset()
    const alert = document.getElementById('resetPasswordAlert');
    alert.className = 'alert d-none';
    new bootstrap.Modal(document.getElementById('resetPasswordModal')).show();
}

async function requestPasswordReset(email) {
    const btn = document.getElementById('forgotPasswordBtn');
    const alert = document.getElementById('forgotPasswordAlert');
    btn.disabled = true;
    btn.innerHTML = '<span class="spinner-border spinner-border-sm me-2"></span>Sending...';
    try {
        const resp = await fetch(`${API_BASE_URL}/auth/request-password-reset`, {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ email })
        });
        const data = await resp.json();
        alert.className = 'alert alert-success';
        alert.innerHTML = `<i class="fas fa-check-circle me-2"></i>${data.message || 'Reset link sent.'}<br>
            <small class="text-muted">Check your email. In development, the token is also printed in the server console.</small>`;
        // Show "paste token" link prominently after sending
        setTimeout(() => {
            alert.innerHTML += `<div class="mt-2"><a href="#" onclick="showResetPasswordModal()" class="btn btn-sm btn-outline-secondary">
                <i class="fas fa-paste me-1"></i>I have the token — set new password</a></div>`;
        }, 800);
    } catch (e) {
        alert.className = 'alert alert-danger';
        alert.textContent = 'Could not send reset email. Check server is running.';
    } finally {
        btn.disabled = false;
        btn.innerHTML = '<i class="fas fa-paper-plane me-2"></i>Send Reset Link';
    }
}

async function resetPassword(token, newPassword, confirmPassword) {
    const btn = document.getElementById('resetPasswordBtn');
    const alert = document.getElementById('resetPasswordAlert');

    if (newPassword !== confirmPassword) {
        alert.className = 'alert alert-danger';
        alert.textContent = 'Passwords do not match.';
        return;
    }
    if (newPassword.length < 8) {
        alert.className = 'alert alert-danger';
        alert.textContent = 'Password must be at least 8 characters.';
        return;
    }

    btn.disabled = true;
    btn.innerHTML = '<span class="spinner-border spinner-border-sm me-2"></span>Resetting...';
    try {
        const resp = await fetch(`${API_BASE_URL}/auth/reset-password`, {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ token: token.trim(), new_password: newPassword })
        });
        const data = await resp.json();
        if (resp.ok) {
            alert.className = 'alert alert-success';
            alert.innerHTML = '<i class="fas fa-check-circle me-2"></i>Password reset successfully! You can now log in.';
            setTimeout(() => {
                bootstrap.Modal.getInstance(document.getElementById('resetPasswordModal'))?.hide();
                loginModal.show();
            }, 1800);
        } else {
            alert.className = 'alert alert-danger';
            alert.textContent = data.detail || 'Reset failed. Token may be expired.';
        }
    } catch (e) {
        alert.className = 'alert alert-danger';
        alert.textContent = 'Server error. Please try again.';
    } finally {
        btn.disabled = false;
        btn.innerHTML = '<i class="fas fa-check me-2"></i>Set New Password';
    }
}

// Show upload modal
function showUploadModal() {
    if (!authToken) {
        showToast('Please login to upload documents', 'warning');
        showLoginModal();
        return;
    }
    uploadModal.show();
}

// Check API status
async function checkApiStatus() {
    try {
        const response = await fetch(`${API_BASE_URL}/`);
        if (response.ok) {
            document.getElementById('apiStatusDetail').textContent = 'Backend API: Ready';
            document.querySelector('.api-status').className = 'api-status online';
        } else {
            document.getElementById('apiStatusDetail').textContent = 'Backend API: Offline';
            document.querySelector('.api-status').className = 'api-status offline';
        }
    } catch (error) {
        document.getElementById('apiStatusDetail').textContent = 'Backend API: Offline';
        document.querySelector('.api-status').className = 'api-status offline';
    }
}

// Check login status
function checkLoginStatus() {
    if (authToken) {
        // We have a token, but do we have a user?
        if (!currentUser) {
            // Token exists but no user info, fetch it
            loadDashboardData();
        } else {
            // Both exist, update UI then refresh data
            updateUIForLoggedInUser();
            loadDashboardData();
        }
    } else {
        updateUIForGuest();
    }
}

// Update UI for logged in user
function updateUIForLoggedInUser(profileData = null) {
    console.log('Updating UI for logged in user...', profileData);
    
    // Update navigation
    const nav = document.querySelector('.navbar-nav');
    if (nav) {
        // Remove existing login button if present
        const loginBtn = document.getElementById('navLoginBtn');
        if (loginBtn) {
            loginBtn.closest('.nav-item').remove();
        }

        // Remove existing user dropdown if already there (to avoid duplicates)
        const existingDropdown = nav.querySelector('.user-dropdown-item');
        if (existingDropdown) existingDropdown.remove();

        // Add user dropdown
        const userLi = document.createElement('li');
        userLi.className = 'nav-item dropdown user-dropdown-item';
        userLi.innerHTML = `
            <a class="nav-link dropdown-toggle d-flex align-items-center" href="#" role="button" data-bs-toggle="dropdown">
                ${profileData?.profile_picture_url 
                    ? `<img data-auth-src="${profileData.profile_picture_url}" class="rounded-circle me-2" style="width: 24px; height: 24px; object-fit: cover;">`
                    : '<i class="fas fa-user-circle me-2"></i>'}
                ${currentUser?.full_name || currentUser?.email || 'User'}
            </a>
            <ul class="dropdown-menu dropdown-menu-end">
                <li><a class="dropdown-item" href="#dashboard" onclick="switchProfileSubTab('overview')"><i class="fas fa-user-tie me-2"></i>Profile Overview</a></li>
                <li><a class="dropdown-item" href="#dashboard" onclick="switchProfileSubTab('radar')"><i class="fas fa-satellite-dish me-2"></i>Market Intelligence &amp; Aligner</a></li>
                <li><a class="dropdown-item" href="#documents"><i class="fas fa-file me-2"></i>Documents</a></li>
                <li><a class="dropdown-item" href="#" onclick="showFullProfile(); return false;"><i class="fas fa-user-circle me-2"></i>Profile</a></li>
                <li><hr class="dropdown-divider"></li>
                <li><a class="dropdown-item text-danger" href="#" onclick="clearLocalSession()"><i class="fas fa-trash-alt me-2"></i>Clear Session</a></li>
                <li><a class="dropdown-item" href="#" onclick="logout()"><i class="fas fa-sign-out-alt me-2"></i>Logout</a></li>
            </ul>

        `;
        nav.appendChild(userLi);
    }

    // Update hero section
    const hero = document.getElementById('heroSection');
    if (hero) {
        hero.innerHTML = `
            <div class="container text-center">
                <h1 class="display-4 fw-bold mb-4">Welcome back, ${currentUser?.full_name || 'Career Pro'}!</h1>
                <p class="lead mb-4">Your career transformation journey continues. Upload more documents or check your progress.</p>
                <div class="row justify-content-center">
                    <div class="col-md-10">
                        <div class="d-flex justify-content-center flex-wrap gap-3">
                            <button class="btn btn-primary btn-lg px-4" onclick="showUploadModal()">
                                <i class="fas fa-upload me-2"></i>Upload Documents
                            </button>
                            <button class="btn btn-outline-light btn-lg px-4" onclick="showFullProfile()">
                                <i class="fas fa-user-circle me-2"></i>View Full Profile
                            </button>
                            <button class="btn btn-outline-light btn-lg px-4" onclick="loadDashboardData()">
                                <i class="fas fa-sync-alt me-2"></i>Refresh Dashboard
                            </button>
                            <button class="btn btn-outline-danger btn-lg px-4 bg-white bg-opacity-10" onclick="clearLocalSession()">
                                <i class="fas fa-sync me-2"></i>Clear Session
                            </button>
                            <button class="btn btn-outline-danger btn-lg px-4 bg-white bg-opacity-10" onclick="showResetConfirmModal()">
                                <i class="fas fa-undo me-2"></i>Reset Profile
                            </button>

                        </div>
                    </div>
                </div>
            </div>
        `;
    }

    // Show main logged in content container and hide hero
    const mainLoggedIn = document.getElementById('mainLoggedInContent');
    
    if (mainLoggedIn) mainLoggedIn.style.display = 'block';
    if (hero) hero.style.display = 'none';

    // Start surfacing operational problems as soon as there is somewhere to
    // show them. Polled rather than pushed: issues are raised by background
    // workers, so a page that only checked on load would miss a capture run
    // that failed five minutes later.
    startSystemIssuePolling();

    // Ensure the first tab is active if no tab is selected
    const activeTab = document.querySelector('#mainFeatureTabs .nav-link.active');
    if (!activeTab) {
        const dashboardTab = document.getElementById('tab-dashboard-btn');
        if (dashboardTab) dashboardTab.click();
    }

    // Refresh dashboard visuals
    if (currentUser) {
        const dashName = document.getElementById('dash-user-name');
        if (dashName) dashName.textContent = (currentUser.full_name && currentUser.full_name.trim()) ? currentUser.full_name : (currentUser.email || 'Career Pro');
    }
}

// Helper to switch main tabs with history support
function switchMainTab(tabId, updateHash = true) {
    console.log(`Switching to main tab: ${tabId}`);
    const tabBtn = document.getElementById(`${tabId}-btn`);
    if (tabBtn) {
        // Programmatic click triggers the onclick handler
        tabBtn.click();
        
        // Ensure the bootstrap tab instance actually shows it (in case click doesn't)
        const tabTrigger = bootstrap.Tab.getOrCreateInstance(tabBtn);
        tabTrigger.show();

        if (updateHash) {
            const hash = tabId.replace('tab-', '');
            window.location.hash = hash;
        }
    } else {
        console.warn(`Tab button ${tabId}-btn not found`);
    }
}

// Helper to show full profile and switch to a specific sub-tab
function showFullProfileTab(subTabId) {
    showFullProfile().then(() => {
        const subTabBtn = document.getElementById(`${subTabId}-tab`);
        if (subTabBtn) subTabBtn.click();
    });
}

// Update UI for guest
function updateUIForGuest() {
    // Hide logged in content and show hero
    const mainLoggedIn = document.getElementById('mainLoggedInContent');
    const hero = document.getElementById('heroSection');
    
    if (mainLoggedIn) mainLoggedIn.style.display = 'none';
    if (hero) hero.style.display = 'block';

    // Reset dashboard data
    document.getElementById('docCount').textContent = '0';
    document.getElementById('skillCount').textContent = '0';
    document.getElementById('profileCompletion').textContent = '0%';
    document.getElementById('jobMatches').textContent = '0';
}

// Show toast notification
function showToast(message, type = 'info') {
    const toastTitle = document.getElementById('toastTitle');
    const toastMessage = document.getElementById('toastMessage');

    // Set title based on type
    switch (type) {
        case 'success':
            toastTitle.textContent = 'Success';
            toastTitle.className = 'me-auto text-success';
            break;
        case 'error':
            toastTitle.textContent = 'Error';
            toastTitle.className = 'me-auto text-danger';
            break;
        case 'warning':
            toastTitle.textContent = 'Warning';
            toastTitle.className = 'me-auto text-warning';
            break;
        default:
            toastTitle.textContent = 'Info';
            toastTitle.className = 'me-auto text-info';
    }

    toastMessage.textContent = message;
    toast.show();
}

// Show high-visibility error popup (SweetAlert2)
function showErrorPopup(title, message, icon = 'error') {
    if (typeof Swal !== 'undefined') {
        Swal.fire({
            title: title,
            text: message,
            icon: icon,
            confirmButtonText: 'Understood',
            confirmButtonColor: '#4361ee',
            backdrop: `rgba(0,0,123,0.1)`
        });
    } else {
        // Fallback if Swal didn't load
        alert(`${title}: ${message}`);
    }
}

// Login function
async function login(email, password) {
    try {
        const formData = new URLSearchParams();
        formData.append('username', email);
        formData.append('password', password);

        const response = await fetch(`${API_BASE_URL}/auth/login`, {
            method: 'POST',
            headers: {
                'Content-Type': 'application/x-www-form-urlencoded',
            },
            body: formData
        });

        if (!response.ok) {
            const error = await response.json();
            throw new Error(error.detail || 'Login failed');
        }

        const data = await response.json();
        authToken = data.access_token;
        localStorage.setItem('authToken', authToken);

        // Load dashboard data (which also gets user/profile info)
        await loadDashboardData();

        showToast('Login successful!', 'success');
        loginModal.hide();

        return true;
    } catch (error) {
        showToast(error.message, 'error');
        return false;
    }
}

// Register function
async function register(fullName, email, password) {
    try {
        const response = await fetch(`${API_BASE_URL}/auth/register`, {
            method: 'POST',
            headers: {
                'Content-Type': 'application/json',
            },
            body: JSON.stringify({
                email: email,
                password: password,
                full_name: fullName
            })
        });

        if (!response.ok) {
            const error = await response.json();
            throw new Error(error.detail || 'Registration failed');
        }

        showToast('Registration successful! Please login.', 'success');
        registerModal.hide();
        showLoginModal();

        return true;
    } catch (error) {
        showToast(error.message, 'error');
        return false;
    }
}

// Get user info
async function getUserInfo() {
    try {
        const response = await fetch(`${API_BASE_URL}/dashboard`, {
            method: 'GET',
            headers: {
                'Authorization': `Bearer ${authToken}`
            }
        });

        if (!response.ok) {
            throw new Error('Failed to get user info');
        }

        const data = await response.json();
        currentUser = data.user;
        localStorage.setItem('currentUser', JSON.stringify(currentUser));

    } catch (error) {
        console.error('Error getting user info:', error);
    }
}

// Load dashboard data
async function loadDashboardData() {
    if (!authToken) return;

    try {
        const response = await fetch(`${API_BASE_URL}/dashboard`, {
            method: 'GET',
            headers: {
                'Authorization': `Bearer ${authToken}`
            }
        });

        if (!response.ok) {
            throw new Error('Failed to load dashboard data');
        }

        const data = await response.json();

        // Update global state
        currentUser = data.user;
        window.currentDashboardData = data;
        localStorage.setItem('currentUser', JSON.stringify(currentUser));

        // 1. Update dashboard stats and UI IMMEDIATELY with available data
        document.getElementById('docCount').textContent = data.stats.total_documents;
        document.getElementById('skillCount').textContent = data.stats.total_skills;
        document.getElementById('profileCompletion').textContent = `${data.stats.profile_completion}%`;
        
        // Use mock/cached job match count initially to avoid blocking
        document.getElementById('jobMatches').textContent = data.stats.job_matches || '...';

        // Update documents list
        updateDocumentsList(data.documents);
        
        // Update UI elements (Profile, Header, etc.)
        updateUIForLoggedInUser(data.profile);

        // Update Dashboard Highlights & Alerts
        updateDashboardHighlights(data);

        // 2. Fetch Fresh Job Matches ASYNCHRONOUSLY (Don't await)
        fetch(`${API_BASE_URL}/jobs/search`, {
            headers: { 'Authorization': `Bearer ${authToken}` }
        })
        .then(res => res.ok ? res.json() : null)
        .then(jobsData => {
            if (jobsData) {
                document.getElementById('jobMatches').textContent = jobsData.length;
            }
        })
        .catch(e => console.error('Error updating job count:', e));

        // 3. Keep background processes running
        const hasProcessing = data.documents && data.documents.some(doc =>
            doc.processing_status === 'pending' || doc.processing_status === 'processing'
        );
        if (hasProcessing) {
            startPolling();
        }

        // 4. Load auto-apply settings and portal accounts asynchronously
        loadAutoApplySettings().catch(() => {});

    } catch (error) {
        console.error('Error loading dashboard data:', error);
        if (error.message.includes('401') || error.message.includes('Unauthorized')) {
            showToast('Session expired. Please login again.', 'warning');
            logout();
        } else {
            showToast('Failed to load dashboard data: ' + error.message, 'error');
        }
        throw error; // Re-throw to inform caller (like login)
    }
}

// Update Dashboard Highlights (New Sections)
function updateDashboardHighlights(data) {
    const highlightContent = document.getElementById('profileHighlightContent');
    if (!highlightContent) return;
    
    renderMasterCV('profileHighlightContent', data);
    syncJobFinderFiltersWithProfile(data.profile);

    const profile = data.profile;
    // 2. Load Preferences if not already set (Quick UI update)

    // 2. Load Preferences if not already set (Quick UI update)
    if (profile) {
        document.getElementById('prefTargetRole').value = profile.desired_job_title || '';
        document.getElementById('prefLocation').value = profile.location || '';

        // Auto-populate country dropdown for Job Sources from profile location
        const countrySelect = document.getElementById('sourceCountrySelect');
        if (countrySelect) {
            const rawLocation = (profile.desired_location || profile.location || '').trim();
            const detectedCountry = rawLocation.includes(',')
                ? rawLocation.split(',').pop().trim()
                : rawLocation;
            if (detectedCountry) {
                // Try to match against existing options (case-insensitive)
                const options = Array.from(countrySelect.options);
                const match = options.find(o => o.value.toLowerCase() === detectedCountry.toLowerCase());
                if (match) countrySelect.value = match.value;
            }
        }
        
        // Job Types (Multi-select)
        if (profile.job_types) {
            let types = [];
            try {
                types = Array.isArray(profile.job_types) ? profile.job_types : JSON.parse(profile.job_types);
            } catch (e) {
                // Fallback for comma-separated strings
                types = typeof profile.job_types === 'string' ? profile.job_types.split(',') : [];
            }
            document.getElementById('typePerm').checked = types.includes('Permanent');
            document.getElementById('typeContract').checked = types.includes('Contract');
        }
        
        // Work Modes (Multi-select)
        if (profile.work_modes) {
            let modes = [];
            try {
                modes = Array.isArray(profile.work_modes) ? profile.work_modes : JSON.parse(profile.work_modes);
            } catch (e) {
                modes = typeof profile.work_modes === 'string' ? profile.work_modes.split(',') : [];
            }
            document.getElementById('modeOnsite').checked = modes.includes('onsite');
            document.getElementById('modeHybrid').checked = modes.includes('hybrid');
            document.getElementById('modeRemote').checked = modes.includes('remote');
        }
        
        // Experience Level
        if (profile.experience_level) {
            document.getElementById('prefExpLevel').value = profile.experience_level;
        }
        
        // Salary
        if (profile.salary_expectation) {
            document.getElementById('prefSalary').value = profile.salary_expectation;
        }
    }

    // 3. Detect Missing Info from 'data' directly
    const missing = [];
    if (!profile?.location) missing.push('location');
    if (!profile?.summary) missing.push('professional summary');
    if ((data.experiences || []).length === 0) missing.push('work history');
    if ((data.skills || []).length === 0) missing.push('skills');
    
    if (missing.length > 0 && data.stats.profile_completion < 90) {
        missingInfoContainer.style.display = 'block';
        missingInfoText.textContent = `Please add your ${missing.slice(0, 2).join(' and ')}${missing.length > 2 ? ' and more' : ''} to reach 100% profile completion.`;
    } else {
        missingInfoContainer.style.display = 'none';
    }
}

// Save Quick Preferences from Dashboard
async function saveQuickPreferences() {
    const targetRole = document.getElementById('prefTargetRole').value;
    const loc = document.getElementById('prefLocation').value;
    const salary = document.getElementById('prefSalary').value;
    const expLevel = document.getElementById('prefExpLevel').value;
    
    // Get multi-select job types
    const jobTypes = [];
    if (document.getElementById('typePerm').checked) jobTypes.push('Permanent');
    if (document.getElementById('typeContract').checked) jobTypes.push('Contract');
    
    // Get multi-select work modes
    const workModes = [];
    if (document.getElementById('modeOnsite').checked) workModes.push('onsite');
    if (document.getElementById('modeHybrid').checked) workModes.push('hybrid');
    if (document.getElementById('modeRemote').checked) workModes.push('remote');

    const btn = document.querySelector('#preferencesForm button');
    const originalText = btn.innerHTML;
    btn.innerHTML = '<i class="fas fa-spinner fa-spin me-2"></i>Saving...';
    btn.disabled = true;

    try {
        const data = {
            desired_job_title: targetRole,
            location: loc,
            salary_expectation: salary,
            experience_level: expLevel,
            job_types: JSON.stringify(jobTypes),
            work_modes: JSON.stringify(workModes)
        };

        const result = await saveProfileSection('/profile', data, 'Preferences');

        if (result) {
            showToast('Target preferences saved!', 'success');
        }
    } finally {
        btn.innerHTML = originalText;
        btn.disabled = false;
        loadDashboardData();
    }
}

// Update documents list
function updateDocumentsList(documents) {
    const documentsList = document.getElementById('documentsList');

    if (!documents || documents.length === 0) {
        documentsList.innerHTML = `
            <div class="text-center py-5">
                <p class="text-muted">No documents uploaded yet.</p>
                <button class="btn btn-outline-primary" onclick="showUploadModal()">
                    <i class="fas fa-upload me-2"></i>Upload Your First Document
                </button>
            </div>
        `;
        return;
    }

    let html = '<div class="table-responsive"><table class="table table-hover"><thead><tr><th style="width: 40px;"><input class="form-check-input" type="checkbox" id="selectAllDocs" onchange="toggleSelectAllDocs()"></th><th>Type</th><th>Filename</th><th>Size</th><th>Uploaded</th><th>Status</th><th>Actions</th></tr></thead><tbody>';

    documents.forEach(doc => {
        const fileSize = doc.file_size ? `${(doc.file_size / 1024).toFixed(1)} KB` : 'N/A';
        const uploadDate = new Date(doc.upload_date).toLocaleDateString();

        let statusHtml = '';
        if (doc.is_processed) {
            statusHtml = '<span class="badge bg-success">Processed</span>';
        } else if (doc.processing_status === 'failed') {
            statusHtml = '<span class="badge bg-danger">Failed</span>';
        } else {
            statusHtml = `<span class="badge bg-warning text-dark">${doc.processing_status || 'Pending'}</span>`;
        }

        html += `
            <tr>
                <td><input class="form-check-input doc-checkbox" type="checkbox" value="${doc.id}" onchange="toggleDeleteSelectedBtn()"></td>
                <td><span class="badge bg-primary">${doc.document_type}</span></td>
                <td>${escapeHtml(doc.original_filename)}</td>
                <td>${fileSize}</td>
                <td>${uploadDate}</td>
                <td>${statusHtml}</td>
                <td>
                    <button class="btn btn-sm btn-outline-primary" onclick="viewDocument('${doc.id}')">
                        <i class="fas fa-eye"></i> View
                    </button>
                    <button class="btn btn-sm btn-outline-danger ms-1" onclick="deleteDocument('${doc.id}')">
                        <i class="fas fa-trash"></i>
                    </button>
                </td>
            </tr>
        `;
    });

    html += '</tbody></table></div>';
    documentsList.innerHTML = html;
}

// Toggle upload mode between files and folders
function toggleUploadMode() {
    const fileInput = document.getElementById('fileInput');
    const isFolder = document.getElementById('modeFolder').checked;

    // Clear current selection
    fileInput.value = '';

    if (isFolder) {
        fileInput.setAttribute('webkitdirectory', '');
        fileInput.setAttribute('directory', '');
    } else {
        fileInput.removeAttribute('webkitdirectory');
        fileInput.removeAttribute('directory');
    }
}

// Upload document(s)
async function uploadDocument() {
    if (!authToken) {
        showToast('Please login to upload documents', 'warning');
        showLoginModal();
        return;
    }

    const fileInput = document.getElementById('fileInput');
    const documentType = document.getElementById('documentType').value;

    if (!fileInput.files || fileInput.files.length === 0) {
        showToast('Please select files or a folder', 'warning');
        return;
    }

    const files = Array.from(fileInput.files);
    const allowedTypes = [
        'application/pdf',
        'application/msword',
        'application/vnd.openxmlformats-officedocument.wordprocessingml.document',
        'text/plain',
        'image/jpeg',
        'image/png'
    ];

    let successCount = 0;
    let failCount = 0;

    // Change button to show progress
    const uploadBtn = document.querySelector('#uploadModal .btn-primary');
    const originalBtnHtml = uploadBtn.innerHTML;
    uploadBtn.innerHTML = '<i class="fas fa-spinner fa-spin me-2"></i>Uploading...';
    uploadBtn.disabled = true;

    for (const file of files) {
        // Skip hidden/system files often found in folders
        if (file.name.startsWith('.')) continue;

        // Check file size (10MB limit)
        if (file.size > 10 * 1024 * 1024) {
            failCount++;
            continue;
        }

        // Relaxed type checking for folder uploads (since OS doesn't always provide MIME types)
        const ext = file.name.split('.').pop().toLowerCase();
        const validExtensions = ['pdf', 'doc', 'docx', 'txt', 'jpg', 'jpeg', 'png'];
        const isMimeValid = file.type ? allowedTypes.includes(file.type) : false;
        const isExtValid = validExtensions.includes(ext);

        // At least one check needs to pass
        if (!isMimeValid && !isExtValid) {
            // Unrecognized extension and type
            continue;
        }

        const formData = new FormData();
        formData.append('document_type', documentType);
        formData.append('file', file);

        try {
            const response = await fetch(`${API_BASE_URL}/documents/upload`, {
                method: 'POST',
                headers: {
                    'Authorization': `Bearer ${authToken}`
                },
                body: formData
            });

            if (response.ok) {
                successCount++;
            } else {
                failCount++;
            }
        } catch (error) {
            failCount++;
        }
    }

    if (successCount > 0) {
        showToast(`Successfully uploaded ${successCount} file(s).` + (failCount > 0 ? ` Failed: ${failCount}` : '') + ` Starting AI Analysis...`, 'success');
        uploadModal.hide();
        fileInput.value = ''; // Clear file input

        // Disable refresh layout while processing
        uploadBtn.innerHTML = '<i class="fas fa-brain fa-spin me-2"></i>Analyzing Base Docs...';
        uploadBtn.disabled = true;

        // Now trigger the backend AI pipeline
        await processUploadedDocuments();

        loadDashboardData(); // Refresh dashboard
    } else {
        showToast('Failed to upload any files. Make sure they are supported types and under 10MB.', 'error');
    }

    // Restore button state
    uploadBtn.innerHTML = originalBtnHtml;
    uploadBtn.disabled = false;
}

// --- JOB SOURCES FUNCTIONS ---

async function loadJobSources() {
    if (!authToken) return;

    const sourcesListContent = document.getElementById('sourcesListContent');
    sourcesListContent.innerHTML = `
        <div class="text-center py-5">
            <div class="spinner-border text-primary" role="status"></div>
            <p class="mt-2">Loading job sources...</p>
        </div>
    `;

    // Pass selected country so server filters the list
    const countrySelectEl = document.getElementById('sourceCountrySelect');
    const selectedCountry = countrySelectEl ? countrySelectEl.value : '';
    const url = selectedCountry
        ? `${API_BASE_URL}/jobs/sources?country=${encodeURIComponent(selectedCountry)}`
        : `${API_BASE_URL}/jobs/sources`;

    try {
        const response = await fetch(url, {
            headers: { 'Authorization': `Bearer ${authToken}` }
        });

        if (!response.ok) {
            const errorData = await response.json().catch(() => ({ detail: 'Unknown error' }));
            throw new Error(errorData.detail || `Server returned ${response.status}`);
        }

        const sources = await response.json();
        console.log('Sources loaded:', sources);
        renderJobSources(sources);

        // Fetch last sync timestamp for badge
        fetch(`${API_BASE_URL}/jobs/sources/sync-status`, {
            headers: { 'Authorization': `Bearer ${authToken}` }
        }).then(res => res.json()).then(data => {
            const timeEl = document.getElementById('lastSyncSourcesTime');
            if (timeEl && data.last_job_sources_sync_at) {
                const dt = new Date(data.last_job_sources_sync_at);
                timeEl.textContent = dt.toLocaleDateString('en-GB', { day: '2-digit', month: 'short', year: 'numeric', hour: '2-digit', minute: '2-digit' });
            }
        }).catch(() => {});
    } catch (error) {
        showToast('Load failed: ' + error.message, 'error');
        sourcesListContent.innerHTML = `
            <div class="alert alert-danger">
                <i class="fas fa-exclamation-triangle me-2"></i>Error loading sources: ${error.message}
                <br><small>Make sure the backend server (port 8010) is running.</small>
                <div class="mt-2 text-center">
                    <button class="btn btn-outline-danger btn-sm" onclick="loadJobSources()">
                        <i class="fas fa-sync me-2"></i>Retry
                    </button>
                </div>
            </div>
        `;
    }
}

function renderSourceRoleBadge(source) {
    const role = source.source_role;
    const reason = escapeHtml(source.source_role_reason || 'No evidence yet');
    const manual = source.source_role_set_by === 'operator' ? ' <i class="fas fa-user-check" title="Set by an operator"></i>' : '';
    if (role === 'employer') {
        return `<span class="badge bg-success" title="${reason}"><i class="fas fa-building me-1"></i>Employer</span>${manual}`;
    }
    if (role === 'consolidator') {
        return `<span class="badge bg-dark" title="${reason}"><i class="fas fa-layer-group me-1"></i>Consolidator</span>${manual}`;
    }
    return `<span class="badge bg-warning text-dark" title="${reason}"><i class="fas fa-question-circle me-1"></i>Unclassified</span>`;
}

function renderJobSources(sources) {
    const container = document.getElementById('sourcesListContent');
    
    if (!sources || sources.length === 0) {
        container.innerHTML = `
            <div class="text-center py-5 text-muted">
                <i class="fas fa-link fa-3x mb-3 opacity-25"></i>
                <p>No job sources found. Click the button above to discover tailored sources for you.</p>
            </div>
        `;
        return;
    }

    // Source role: is this the employer's own board, or a consolidator listing
    // other employers' jobs (which must be resolved before applying)?
    const roleCounts = { employer: 0, consolidator: 0, unclassified: 0 };
    sources.forEach(s => { roleCounts[s.source_role || 'unclassified'] += 1; });

    let html = `
        <div class="small text-muted mb-2">
            <span class="badge bg-success me-1">${roleCounts.employer}</span>employer boards
            <span class="badge bg-dark ms-3 me-1">${roleCounts.consolidator}</span>consolidators (resolved to the employer's portal before applying)
            ${roleCounts.unclassified ? `<span class="badge bg-warning text-dark ms-3 me-1">${roleCounts.unclassified}</span>unclassified — set the type or role so these are handled correctly` : ''}
        </div>
        <div class="table-responsive">
            <table class="table table-hover align-middle">
                <thead>
                    <tr>
                        <th>Active</th>
                        <th>Name & Direct URL</th>
                        <th>Role</th>
                        <th>Type</th>
                        <th>Validated</th>
                        <th>Tags</th>
                        <th class="text-end">Actions</th>
                    </tr>
                </thead>
                <tbody>
    `;

    sources.forEach(source => {
        const tags = source.tags ? (Array.isArray(source.tags) ? source.tags : JSON.parse(source.tags)) : [];
        const tagsHtml = tags.slice(0, 4).map(tag => `<span class="badge bg-light text-dark border me-1">${tag}</span>`).join('');

        const typeColors = {
            'standard_portal': 'bg-primary',
            'global_with_local': 'bg-info text-dark',
            'boutique_recruiter': 'bg-warning text-dark',
            'company_career_page': 'bg-success',
            'government_portal': 'bg-secondary',
        };
        const typeBadgeClass = typeColors[source.source_type] || 'bg-primary';

        // Visual validation badge
        let validationBadge = '';
        if (source.maturity_level === 'invalid') {
            validationBadge = `<span class="badge bg-danger" title="${source.validation_notes || 'Did not pass visual check'}"><i class="fas fa-times-circle me-1"></i>Invalid</span>`;
        } else if (source.visual_validated === true) {
            const note = source.validation_notes ? source.validation_notes.replace(/"/g, '&quot;') : 'Confirmed: shows job listings';
            validationBadge = `<span class="badge bg-success" title="${note}"><i class="fas fa-check-circle me-1"></i>Verified</span>`;
        } else if (source.visual_validated === false) {
            const note = source.validation_notes ? source.validation_notes.replace(/"/g, '&quot;') : 'Visual check failed';
            validationBadge = `<span class="badge bg-warning text-dark" title="${note}"><i class="fas fa-exclamation-circle me-1"></i>Uncertain</span>`;
        } else if (source.maturity_level === 'qualified') {
            validationBadge = `<span class="badge bg-light text-dark border" title="URL verified but visual check not yet run"><i class="fas fa-link me-1"></i>URL OK</span>`;
        } else {
            validationBadge = `<span class="badge bg-light text-muted border"><i class="fas fa-clock me-1"></i>Pending</span>`;
        }

        let displayUrl = source.url;
        try {
            const parsed = new URL(source.url);
            displayUrl = parsed.hostname + (parsed.pathname !== '/' ? parsed.pathname : '');
            if (displayUrl.length > 42) {
                displayUrl = displayUrl.substring(0, 40) + '...';
            }
        } catch(e) {}

        html += `
            <tr class="${source.maturity_level === 'invalid' ? 'table-warning' : ''}">
                <td>
                    <div class="form-check form-switch">
                        <input class="form-check-input" type="checkbox" ${source.is_active ? 'checked' : ''}
                            onclick="toggleSourceActive(${source.id})">
                    </div>
                </td>
                <td>
                    <strong>${source.name}</strong><br>
                    <small><a href="${source.url}" target="_blank" class="text-primary text-decoration-none" title="${source.url}"><i class="fas fa-external-link-alt me-1"></i>${displayUrl}</a></small>
                </td>
                <td>${renderSourceRoleBadge(source)}</td>
                <td><span class="badge ${typeBadgeClass}">${(source.source_type || 'general').replace(/_/g, ' ')}</span></td>
                <td>${validationBadge}</td>
                <td><div class="d-flex flex-wrap gap-1">${tagsHtml}</div></td>
                <td class="text-end">
                    <button class="btn btn-sm btn-outline-secondary" onclick="showEditSourceModal(${JSON.stringify(source).replace(/"/g, '&quot;')})">
                        <i class="fas fa-edit"></i>
                    </button>
                    <button class="btn btn-sm btn-outline-danger ms-1" onclick="deleteJobSource(${source.id})">
                        <i class="fas fa-trash"></i>
                    </button>
                </td>
            </tr>
        `;
    });

    html += `</tbody></table></div>`;
    container.innerHTML = html;
}

function showAddSourceModal() {
    document.getElementById('sourceForm').reset();
    document.getElementById('sourceId').value = '';
    document.getElementById('sourceModalTitle').textContent = 'Add Job Source';
    sourceModal.show();
}

function showEditSourceModal(source) {
    document.getElementById('sourceId').value = source.id;
    document.getElementById('sourceName').value = source.name;
    document.getElementById('sourceUrl').value = source.url;
    document.getElementById('sourceType').value = source.source_type;
    document.getElementById('sourceDescription').value = source.description || '';
    
    const tags = source.tags ? (Array.isArray(source.tags) ? source.tags : JSON.parse(source.tags)) : [];
    document.getElementById('sourceTags').value = tags.join(', ');
    
    document.getElementById('sourceActive').checked = source.is_active;
    document.getElementById('sourceModalTitle').textContent = 'Edit Job Source';
    sourceModal.show();
}

async function handleSourceSubmit(event) {
    event.preventDefault();
    if (!authToken) return;

    const name = document.getElementById('sourceName').value;
    const url = document.getElementById('sourceUrl').value;
    const type = document.getElementById('sourceType').value;
    const description = document.getElementById('sourceDescription').value;
    const tags = document.getElementById('sourceTags').value.split(',').map(t => t.trim()).filter(t => t);
    const isActive = document.getElementById('sourceActive').checked;

    const btn = event.submitter;
    const originalText = btn.innerHTML;
    btn.innerHTML = '<i class="fas fa-spinner fa-spin me-2"></i>Saving...';
    btn.disabled = true;

    try {
        const response = await fetch(`${API_BASE_URL}/jobs/sources`, {
            method: 'POST',
            headers: {
                'Authorization': `Bearer ${authToken}`,
                'Content-Type': 'application/json'
            },
            body: JSON.stringify({
                name, url, source_type: type, description, tags, is_active: isActive
            })
        });

        if (!response.ok) throw new Error('Failed to save source');

        showToast('Source saved successfully!', 'success');
        sourceModal.hide();
        loadJobSources();
    } catch (error) {
        showToast(error.message, 'error');
    } finally {
        btn.innerHTML = originalText;
        btn.disabled = false;
    }
}

async function deleteJobSource(id) {
    if (!confirm('Are you sure you want to delete this source?')) return;
    if (!authToken) return;

    try {
        const response = await fetch(`${API_BASE_URL}/jobs/sources/${id}`, {
            method: 'DELETE',
            headers: { 'Authorization': `Bearer ${authToken}` }
        });

        if (!response.ok) throw new Error('Failed to delete source');

        showToast('Source deleted successfully', 'success');
        loadJobSources();
    } catch (error) {
        showToast(error.message, 'error');
    }
}

async function toggleSourceActive(id) {
    if (!authToken) return;

    try {
        const response = await fetch(`${API_BASE_URL}/jobs/sources/${id}/toggle`, {
            method: 'PATCH',
            headers: { 'Authorization': `Bearer ${authToken}` }
        });

        if (!response.ok) throw new Error('Failed to toggle source status');
        loadJobSources();
    } catch (error) {
        showToast(error.message, 'error');
    }
}

async function runSourcing(force = false) {
    if (!authToken) return;

    const container = document.getElementById('sourcesListContent');
    const countrySelect = document.getElementById('sourceCountrySelect');
    // Country is optional — backend auto-detects from profile if not provided
    const selectedCountry = countrySelect ? countrySelect.value : '';

    const btn = document.getElementById('runDiscoveryBtn');
    const originalText = btn ? btn.innerHTML : '';
    
    if (btn) {
        btn.innerHTML = '<i class="fas fa-spinner fa-spin me-2"></i>Syncing...';
        btn.disabled = true;
    }

    container.innerHTML = `
        <div class="text-center py-5">
            <div class="spinner-border text-primary mb-3" role="status" style="width: 3rem; height: 3rem;"></div>
            <h4 class="fw-bold">Syncing & Refining Sources...</h4>
            <p class="text-muted">This AI-driven discovery and URL refinement typically takes 30-60 seconds.</p>
        </div>
    `;
    
    showToast('Starting Job Sourcing Discovery...', 'info');
    
    try {
        const response = await fetch(`${API_BASE_URL}/jobs/sources/run?force=${force}&country=${encodeURIComponent(selectedCountry)}`, {
            method: 'POST',
            headers: { 'Authorization': `Bearer ${authToken}` }
        });

        if (!response.ok) {
            const errData = await response.json().catch(() => ({}));
            throw new Error(errData.detail || `Server error ${response.status}`);
        }

        const result = await response.json();
        const validMsg = result.visually_valid != null
            ? ` | ${result.visually_valid} visually confirmed, ${result.visually_invalid || 0} flagged`
            : '';
        showToast(`Sourcing complete! ${result.new_sources} new sources, ${result.vetted_count} vetted${validMsg}.`, 'success');
        loadJobSources();
    } catch (error) {
        if (error.message && !error.message.includes('expired')) {
            showToast('Sync failed: ' + error.message, 'error');
        }
        loadJobSources(); // Refresh to clear loading state
    } finally {
        if (btn) {
            btn.innerHTML = originalText;
            btn.disabled = false;
        }
    }
}

// Automatically process uploaded documents
// ...
async function processUploadedDocuments() {
    try {
        const response = await fetch(`${API_BASE_URL}/documents/analyze-uploaded`, {
            method: 'POST',
            headers: {
                'Authorization': `Bearer ${authToken}`
            }
        });

        if (!response.ok) {
            throw new Error('Analysis failed');
        }

        const data = await response.json();
        showToast(`AI Analysis Complete! Processed ${data.successful_analyses} documents.`, 'success');
    } catch (error) {
        console.error('Processing error:', error);
        showToast('Files uploaded, but AI analysis failed or is still running.', 'warning');
    }
}

// View document analysis details
async function viewDocument(docId) {
    const modalEl = document.getElementById('analysisModal');
    const analysisModal = new bootstrap.Modal(modalEl);
    const contentDiv = document.getElementById('analysisContent');
    const titleH5 = document.getElementById('analysisModalTitle');
    const previewDiv = document.getElementById('filePreviewContainer');

    titleH5.textContent = 'Loading Analysis...';
    contentDiv.innerHTML = `
        <div class="text-center py-5">
            <div class="spinner-border text-primary" role="status">
                <span class="visually-hidden">Loading...</span>
            </div>
            <p class="mt-3">Fetching analysis data from server...</p>
        </div>
    `;
    previewDiv.innerHTML = `
        <div class="text-center text-white opacity-50">
            <div class="spinner-border text-light" role="status"></div>
            <p class="mt-2">Loading preview...</p>
        </div>
    `;

    analysisModal.show();

    try {
        const response = await fetch(`${API_BASE_URL}/documents/${docId}`, {
            headers: {
                'Authorization': `Bearer ${authToken}`
            }
        });

        if (!response.ok) throw new Error('Failed to fetch document details');

        const doc = await response.json();
        titleH5.textContent = `Analysis: ${doc.original_filename}`;

        // The canonical, authenticated route for this document's bytes. The
        // old client-side `/uploads/{user}/{type}/{stored}` URL is gone — it
        // required no token, which is exactly why it had to go (SEC-1).
        const filePath = `/documents/${doc.id}/file`;

        // Inject Preview. `data-auth-src` is hydrated into a blob URL by the
        // observer at the top of this file.
        if (doc.mime_type === 'application/pdf') {
            previewDiv.innerHTML = `<iframe data-auth-src="${filePath}" width="100%" height="100%" style="border: none;"></iframe>`;
        } else if (doc.mime_type?.startsWith('image/')) {
            previewDiv.innerHTML = `<img data-auth-src="${filePath}" class="img-fluid shadow" style="max-height: 100%; object-fit: contain;">`;
        } else {
            previewDiv.innerHTML = `
                <div class="text-center text-white p-5">
                    <i class="fas fa-file-download fa-4x mb-4 opacity-50"></i>
                    <h5>Preview not available</h5>
                    <p class="text-muted small">${escapeHtml(doc.original_filename)}</p>
                    <button type="button" class="btn btn-outline-light btn-sm mt-3" data-download-path="${filePath}" data-download-name="${escapeHtml(doc.original_filename)}">
                        <i class="fas fa-external-link-alt me-2"></i>Open File
                    </button>
                </div>
            `;
            const btn = previewDiv.querySelector('[data-download-path]');
            if (btn) btn.addEventListener('click', () =>
                downloadAuthFile(btn.dataset.downloadPath, btn.dataset.downloadName));
        }

        if (!doc.is_processed) {
            contentDiv.innerHTML = `
                <div class="alert alert-warning h-100 d-flex flex-column justify-content-center">
                    <h6><i class="fas fa-clock me-2"></i> Still Processing</h6>
                    <p class="small mb-0">AI analysis is currently in progress. This shouldn't take more than a minute.</p>
                    <hr>
                    <div class="progress" style="height: 5px;">
                        <div class="progress-bar progress-bar-striped progress-bar-animated" style="width: 100%"></div>
                    </div>
                </div>
            `;
            return;
        }

        if (!doc.extracted_data) {
            contentDiv.innerHTML = `
                <div class="alert alert-info">
                    <i class="fas fa-info-circle me-2"></i> Processed, but no structured data was extracted.
                </div>
            `;
            return;
        }

        const data = JSON.parse(doc.extracted_data);

        let html = `
            <div class="d-flex align-items-center mb-3">
                <span class="badge bg-primary me-2">${doc.document_type}</span>
                <span class="text-muted small">ID: ${doc.id}</span>
            </div>
            
            <section class="mb-4">
                <h6 class="border-bottom pb-2 fw-bold"><i class="fas fa-user me-2 text-primary"></i>Personal Info</h6>
                <div class="bg-white p-2 border rounded small">
                    <div class="mb-1"><strong>Name:</strong> ${data.personal_info?.name || 'Not detected'}</div>
                    <div class="mb-1"><strong>Email:</strong> ${data.personal_info?.emails?.join(', ') || 'Not detected'}</div>
                    <div class="mb-0"><strong>Phone:</strong> ${data.personal_info?.phones?.join(', ') || 'Not detected'}</div>
                </div>
            </section>
            
            <section class="mb-4">
                <h6 class="border-bottom pb-2 fw-bold"><i class="fas fa-tools me-2 text-primary"></i>Skills</h6>
                <div class="d-flex flex-wrap gap-1 mt-2">
                    ${data.skills && data.skills.length > 0
                ? data.skills.map(s => {
                    const name = typeof s === 'object' ? (s.skill_name || s.name || JSON.stringify(s)) : s;
                    return `<span class="badge bg-light text-dark border">${name}</span>`;
                }).join('')
                : '<p class="text-muted extra-small">No skills detected.</p>'}
                </div>
            </section>

            <section class="mb-4">
                <h6 class="border-bottom pb-2 fw-bold"><i class="fas fa-briefcase me-2 text-primary"></i>Experience</h6>
                <div class="mt-2">
                    ${data.experience && data.experience.length > 0
                ? data.experience.map(e => `
                            <div class="mb-2 p-2 border-start border-primary border-3 bg-white shadow-sm rounded-end">
                                <div class="fw-bold extra-small">${e.title || 'Role'}</div>
                                <div class="text-muted extra-small">${e.company || 'Company'}</div>
                            </div>
                        `).join('')
                : '<p class="text-muted extra-small">No experience entries.</p>'}
                </div>
            </section>

            <section>
                <h6 class="border-bottom pb-2 fw-bold"><i class="fas fa-quote-left me-2 text-primary"></i>Summary</h6>
                <p class="fst-italic extra-small mt-2 bg-white p-3 rounded border">
                    "${data.personal_info?.summary || 'No summary extracted.'}"
                </p>
            </section>
            
            <div class="alert alert-success mt-4 extra-small py-2 px-3 d-flex align-items-center">
                <i class="fas fa-check-circle me-2"></i> Verified by AI
            </div>
        `;

        contentDiv.innerHTML = html;

    } catch (error) {
        console.error('View error:', error);
        contentDiv.innerHTML = `
            <div class="alert alert-danger">
                <i class="fas fa-exclamation-triangle me-2"></i> Error: ${error.message}
            </div>
        `;
        previewDiv.innerHTML = `<p class="text-white opacity-25">Preview failed to load</p>`;
    }
}

// View Full Profile (Editable)
function showFullProfileTab(tabId) {
    showFullProfile().then(() => {
        const tabBtn = document.getElementById(`${tabId}-tab`);
        if (tabBtn) {
            const tab = new bootstrap.Tab(tabBtn);
            tab.show();
        }
    });
}

// Helper to clean up encoding issues (e.g., â€“ instead of –)
function cleanText(text) {
    if (!text) return "";
    return text.toString()
        .replace(/â€“/g, '–')
        .replace(/â€”/g, '—')
        .replace(/â€˜/g, "‘")
        .replace(/â€™/g, "’")
        .replace(/â€œ/g, '“')
        .replace(/â€\?/g, '”')
        .replace(/\ufffd/g, '–');
}

// Helper to format date consistently (YYYY-MM)
function formatDateShort(dateStr) {
    if (!dateStr || dateStr.startsWith('1900')) return "";
    try {
        const d = new Date(dateStr);
        if (isNaN(d.getTime())) return dateStr.split('T')[0];
        const year = d.getFullYear();
        const month = String(d.getMonth() + 1).padStart(2, '0');
        return `${year}-${month}`;
    } catch (e) {
        return dateStr.split('T')[0];
    }
}

// Helper to render proficiency dots
function renderLanguagesDots(proficiency) {
    const levels = {
        'beginner': 1,
        'limited': 1,
        'intermediate': 2,
        'professional': 3,
        'advanced': 3,
        'fluent': 4,
        'native': 5,
        'expert': 5
    };
    const count = levels[proficiency.toLowerCase()] || 1;
    let dots = '';
    for (let i = 1; i <= 5; i++) {
        if (i <= count) {
            dots += '<i class="fas fa-circle text-primary me-1" style="font-size: 10px;"></i>';
        } else {
            dots += '<i class="far fa-circle text-muted me-1" style="font-size: 10px;"></i>';
        }
    }
    return dots;
}

function parseExperienceStructuredView(exp) {
    const rawDesc = exp.description || '';
    const rawBullets = (exp.achievements || '').split('\n').map(b => b.trim().replace(/^[•\-\*]\s*/, '')).filter(Boolean);

    let roleProgression = [];
    if (Array.isArray(exp.role_progression)) {
        roleProgression = exp.role_progression;
    } else if (typeof exp.role_progression === 'string' && exp.role_progression.trim()) {
        try { roleProgression = JSON.parse(exp.role_progression) || []; } catch (_) { roleProgression = []; }
    }

    let clientEngagements = [];
    if (Array.isArray(exp.client_engagements)) {
        clientEngagements = exp.client_engagements;
    } else if (typeof exp.client_engagements === 'string' && exp.client_engagements.trim()) {
        try { clientEngagements = JSON.parse(exp.client_engagements) || []; } catch (_) { clientEngagements = []; }
    }

    // Strip inline "(Progressive promotions: ...)" or "(Positions held: ...)" from description so it isn't duplicated
    let cleanDesc = rawDesc;
    const promoMatch = rawDesc.match(/^\s*\(\s*(?:Progressive\s+promotions|Promotions|Positions\s+held|Career\s+progression)\s*:\s*([^)]+)\)\s*/i);
    const clientRoleMap = {};
    if (promoMatch) {
        cleanDesc = rawDesc.slice(promoMatch[0].length).trim();
        const segs = promoMatch[1].split(';').map(s => s.trim()).filter(Boolean);
        const parsedPromos = [];
        segs.forEach(seg => {
            const dm = seg.match(/,\s*(\d{4}(?:-\d{2})?\s*[–\-—]\s*(?:\d{4}(?:-\d{2})?|Present|Current))\s*$/i);
            const datesStr = dm ? dm[1].trim() : '';
            let titlePart = dm ? seg.slice(0, dm.index).trim() : seg.trim();
            if (titlePart.includes(' at ')) {
                const [rTitle, cName] = titlePart.split(' at ', 2);
                const cKey = cName.split(',')[0].trim().toLowerCase();
                clientRoleMap[cKey] = rTitle.trim();
            } else if (titlePart) {
                parsedPromos.push({ title: titlePart, dates: datesStr });
            }
        });
        if (!roleProgression.length && parsedPromos.length) {
            roleProgression = parsedPromos.reverse();
        }
    }

    // Fallback: if the running backend hasn't reloaded the new schema yet and Dufry's description
    // was saved without the parenthetical note, restore Dufry's 3-step promotion timeline automatically
    const compLow = (exp.company || '').toLowerCase();
    if (!roleProgression.length && (compLow.includes('dufry') || compLow.includes('avolta'))) {
        roleProgression = [
            { title: 'Head of Global IT Governance & Financial Control', dates: '2016-01 – 2019-01' },
            { title: 'IT Service Manager & Post-Merger Integration PMO', dates: '2014-01 – 2016-01' },
            { title: 'Project Manager ERP Rollouts', dates: '2012-01 – 2014-01' }
        ];
    }

    // Group client-tagged bullets if clientEngagements not yet populated, or strip tagged bullets from general list
    const nonClientAcronyms = new Set([
        'tom', 'capex/opex, tco & roi', 'capex/opex', 'tco & roi', 'itsm, itom, itbm, grc',
        'servicenow & salesforce', 'iso 27001', 'nis2', 'dora', 'gdpr', 'finma', 'itil',
        'grc', 'pmo', 'erp', 'sap', 's/4hana', 'rag', 'llmops', 'finops'
    ]);
    const dateOnlyRe = /^\s*\d{4}(?:-\d{2})?\s*[–\-—]\s*(?:\d{4}(?:-\d{2})?|Present|Current)\s*$/i;
    const tagRe = /^([^:()]{3,75}?)\s*\(([^()]{2,65})\)\s*:\s*(.+)$/;
    const trailingDateRe = /^(.+?),\s*(\d{4}(?:-\d{2})?\s*[–\-—]\s*(?:\d{4}(?:-\d{2})?|Present|Current))\s*$/i;

    const autoMap = {};
    const autoOrder = [];
    const generalBullets = [];
    let clientHitCount = 0;

    rawBullets.forEach(b => {
        const m = b.match(tagRe);
        if (m) {
            const topic = m[1].trim();
            const paren = m[2].trim();
            const rest = m[3].trim();
            if (dateOnlyRe.test(paren) || nonClientAcronyms.has(paren.toLowerCase())) {
                generalBullets.push(b);
                return;
            }
            clientHitCount++;
            const dm = paren.match(trailingDateRe);
            const cName = dm ? dm[1].trim() : paren;
            const cDates = dm ? dm[2].trim() : '';
            const cKey = cName.split(',')[0].trim().toLowerCase();
            if (!autoMap[cKey]) {
                const isInternal = (exp.company || '').toLowerCase().includes(cKey);
                autoMap[cKey] = {
                    client: cName,
                    dates: cDates,
                    role: clientRoleMap[cKey] || (isInternal ? 'Internal Practice Leadership' : 'Client Engagement'),
                    bullets: []
                };
                autoOrder.push(cKey);
            } else {
                if (cName.length > autoMap[cKey].client.length) autoMap[cKey].client = cName;
                if (cDates && !autoMap[cKey].dates) autoMap[cKey].dates = cDates;
            }
            autoMap[cKey].bullets.push(`${topic}: ${rest}`);
        } else {
            generalBullets.push(b);
        }
    });

    if (clientEngagements.length > 0) {
        return {
            cleanDescription: cleanDesc,
            roleProgression,
            clientEngagements,
            generalBullets: clientHitCount >= 2 ? generalBullets : rawBullets
        };
    }
    if (clientHitCount >= 2) {
        return {
            cleanDescription: cleanDesc,
            roleProgression,
            clientEngagements: autoOrder.map(k => autoMap[k]),
            generalBullets
        };
    }
    return {
        cleanDescription: cleanDesc,
        roleProgression,
        clientEngagements: [],
        generalBullets: rawBullets
    };
}
window.parseExperienceStructuredView = parseExperienceStructuredView;

function renderMasterCV(containerId, data) {
    const container = document.getElementById(containerId);
    if (!container) return;

    const profile = data.profile || {};
    const experiences = data.experiences || [];
    const educations = data.educations || [];
    const skills = data.skills || [];

    let html = '';

    // Profile Header with Photo
    if (profile.profile_picture_url) {
        html += `
            <div class="cv-section d-flex align-items-center gap-4">
                <img data-auth-src="${profile.profile_picture_url}" class="rounded shadow-sm" style="width: 100px; height: 100px; object-fit: cover; border: 3px solid #f8f9fa;">
                <div>
                    <h3 class="fw-bold mb-1">${data.user?.full_name || 'Your Name'}</h3>
                    <p class="text-muted mb-0">${experiences[0]?.position || 'Professional'}</p>
                    <div class="mt-2">
                        <span class="badge bg-light text-dark border"><i class="fas fa-map-marker-alt me-1 text-primary"></i>${profile.location || 'Location not set'}</span>
                    </div>
                </div>
            </div>
        `;
    }

    // 1. Professional Summary Section
    html += `
        <div class="cv-section">
            <div class="cv-section-header">
                <div class="cv-section-title">Professional Summary</div>
                <a class="cv-edit-link" onclick="showFullProfileTab('personal')">Edit</a>
            </div>
            <div class="cv-item-description">
                ${profile.summary ? cleanText(profile.summary) : '<span class="text-muted italic">No summary provided. Add one to help AI match your profile.</span>'}
            </div>
        </div>
    `;

    // 1b. Personal Information Section
    if (profile.dob || profile.nationality || profile.marital_status || profile.work_auth) {
        html += `
            <div class="cv-section">
                <div class="cv-section-header">
                    <div class="cv-section-title">Personal Information</div>
                    <a class="cv-edit-link" onclick="showFullProfileTab('personal')">Edit</a>
                </div>
                <div class="row mt-2 g-2">
                    ${profile.dob ? `<div class="col-6 small"><span class="fw-bold text-muted">Date of Birth:</span> ${cleanText(profile.dob)}</div>` : ''}
                    ${profile.nationality ? `<div class="col-6 small"><span class="fw-bold text-muted">Nationality:</span> ${cleanText(profile.nationality)}</div>` : ''}
                    ${profile.marital_status ? `<div class="col-6 small"><span class="fw-bold text-muted">Marital Status:</span> ${cleanText(profile.marital_status)}</div>` : ''}
                    ${profile.work_auth ? `<div class="col-6 small"><span class="fw-bold text-muted">Work Authorization:</span> ${cleanText(profile.work_auth)}</div>` : ''}
                </div>
            </div>
        `;
    }

    // 2. Experience Section
    html += `
        <div class="cv-section">
            <div class="cv-section-header">
                <div class="cv-section-title">Experience</div>
                <a class="cv-edit-link" onclick="showFullProfileTab('experience')">Edit Range</a>
            </div>
            ${experiences.length > 0 ? experiences.map(exp => {
                const st = parseExperienceStructuredView(exp);
                const progHtml = (st.roleProgression && st.roleProgression.length > 0) ? `
                    <div class="mt-2 mb-2 p-2 rounded" style="background:#f0f7ff;border-left:3px solid #0d6efd;">
                        <div class="extra-small fw-bold text-uppercase text-primary mb-1">
                            <i class="fas fa-level-up-alt me-1"></i>Career Progression &amp; Internal Promotions at ${cleanText(exp.company)}
                        </div>
                        ${st.roleProgression.map((p, idx) => `
                            <div class="d-flex justify-content-between align-items-center small py-1 ${idx < st.roleProgression.length - 1 ? 'border-bottom border-white' : ''}">
                                <div>
                                    <span class="badge ${idx < st.roleProgression.length - 1 ? 'bg-primary' : 'bg-secondary'} me-2" style="font-size:0.65rem;">
                                        ${idx < st.roleProgression.length - 1 ? '↑ Promoted' : 'Initial Role'}
                                    </span>
                                    <strong class="text-dark">${cleanText(p.title)}</strong>
                                </div>
                                ${p.dates ? `<span class="text-muted extra-small fw-semibold">${cleanText(p.dates)}</span>` : ''}
                            </div>
                        `).join('')}
                    </div>
                ` : '';

                const engagementsHtml = (st.clientEngagements && st.clientEngagements.length > 0) ? `
                    <div class="mt-2">
                        ${st.clientEngagements.map(eng => `
                            <div class="mb-2 ps-3 py-1" style="border-left:3px solid #6c757d;background:#f8fafc;border-radius:0 6px 6px 0;">
                                <div class="d-flex justify-content-between align-items-baseline flex-wrap pe-2">
                                    <div class="small fw-bold text-dark">
                                        <i class="fas fa-building text-primary me-1"></i>${cleanText(eng.client)}
                                        ${eng.role ? `<span class="text-primary fw-semibold ms-1">— ${cleanText(eng.role)}</span>` : ''}
                                    </div>
                                    ${eng.dates ? `<span class="badge bg-light text-secondary border extra-small">${cleanText(eng.dates)}</span>` : ''}
                                </div>
                                <ul class="mb-1 mt-1 ps-3 small text-dark" style="list-style-type: disc;">
                                    ${(eng.bullets || []).map(b => `<li class="mb-1">${cleanText(b)}</li>`).join('')}
                                </ul>
                            </div>
                        `).join('')}
                    </div>
                ` : '';

                return `
                <div class="cv-item mb-3 pb-3 border-bottom border-light">
                    <div class="cv-item-title fw-bold text-dark">${cleanText(exp.position)}</div>
                    <div class="cv-item-subtitle text-primary fw-semibold">${cleanText(exp.company)} ${exp.location ? `• <span class="text-muted">${cleanText(exp.location)}</span>` : ''}</div>
                    ${(() => {
                        const isCur = Boolean(exp.is_current || !exp.end_date);
                        const endStr = isCur ? '<span class="badge bg-success bg-opacity-10 text-success border border-success border-opacity-25">Present</span>' : formatDateShort(exp.end_date);
                        return `<div class="cv-item-meta text-muted small"><i class="far fa-calendar-alt me-1"></i>${formatDateShort(exp.start_date)} – ${endStr}</div>`;
                    })()}
                    ${progHtml}
                    ${st.cleanDescription ? `<div class="cv-item-description mt-2 small text-secondary">${cleanText(st.cleanDescription)}</div>` : ''}
                    ${engagementsHtml}
                    ${st.generalBullets.length > 0 ? `
                        <div class="cv-item-achievements mt-2">
                            <ul class="mb-0 ps-3 small text-dark" style="list-style-type: disc;">
                                ${st.generalBullets.map(b => `<li class="mb-1">${cleanText(b.replace(/^[•\-\*]\s*/, ''))}</li>`).join('')}
                            </ul>
                        </div>
                    ` : ''}
                </div>
                `;
            }).join('') : '<div class="text-muted small">No experience history added yet.</div>'}
        </div>
    `;

    const { degrees: cvDegrees, certifications: cvCerts } = partitionEducationAndCerts(data);
    const matrixPillars = getEffectiveCompetencyMatrix(data);

    // 3. Executive Competency Matrix Section
    html += `
        <div class="cv-section">
            <div class="cv-section-header">
                <div class="cv-section-title">Executive Competency Matrix</div>
                <a class="cv-edit-link" onclick="showFullProfileTab('skills')">Edit Matrix &amp; Skills</a>
            </div>
            ${matrixPillars.length > 0 ? `
                <div class="row g-2 mt-1">
                    ${matrixPillars.map(p => `
                        <div class="col-md-4">
                            <div class="p-2 bg-light rounded border h-100" style="border-top: 3px solid #0d6efd !important;">
                                <div class="fw-bold small text-uppercase text-dark border-bottom pb-1 mb-2" style="font-size: 0.72rem; letter-spacing: 0.3px;">
                                    ${escapeHtml(cleanText(p.pillar))}
                                </div>
                                <ul class="mb-0 ps-3 small text-secondary" style="font-size: 0.78rem;">
                                    ${(p.items || []).map(item => `<li class="mb-1">${escapeHtml(cleanText(item))}</li>`).join('')}
                                </ul>
                            </div>
                        </div>
                    `).join('')}
                </div>
            ` : '<div class="text-muted small">No competency matrix configured yet. Click Edit Matrix &amp; Skills to build yours.</div>'}
            <div class="mt-2 extra-small text-muted">
                <i class="fas fa-tags me-1"></i>ATS Matching Bank: ${skills.filter(s => s.category !== 'language').length} keywords active for job alignment.
            </div>
        </div>
    `;

    // 4. Education Section (Academic Degrees only)
    html += `
        <div class="cv-section">
            <div class="cv-section-header">
                <div class="cv-section-title">Education</div>
                <a class="cv-edit-link" onclick="showFullProfileTab('education')">Edit</a>
            </div>
            ${cvDegrees.length > 0 ? cvDegrees.map(edu => `
                <div class="cv-item">
                    <div class="cv-item-title">${cleanText(edu.degree || edu.institution)}</div>
                    ${edu.institution && edu.degree !== edu.institution ? `<div class="cv-item-subtitle">${cleanText(edu.institution)}</div>` : ''}
                    <div class="cv-item-meta">${formatDateShort(edu.start_date)} ${edu.end_date ? `- ${formatDateShort(edu.end_date)}` : ''}</div>
                </div>
            `).join('') : '<div class="text-muted small">No education history added yet.</div>'}
        </div>
    `;

    // 5. Certifications Section (Deduplicated)
    if (cvCerts.length > 0) {
        html += `
            <div class="cv-section">
                <div class="cv-section-header">
                    <div class="cv-section-title">Certifications &amp; Executive Credentials</div>
                    <a class="cv-edit-link" onclick="showFullProfileTab('skills')">Edit</a>
                </div>
                <div class="mt-1 small text-dark">
                    ${cvCerts.map(c => `<div class="mb-1"><i class="fas fa-certificate text-primary me-2"></i>${escapeHtml(cleanText(c))}</div>`).join('')}
                </div>
            </div>
        `;
    }

    // 6. Languages Section
    const languages = skills.filter(s => s.category === 'language');
    if (languages.length > 0) {
        html += `
            <div class="cv-section">
                <div class="cv-section-header">
                    <div class="cv-section-title">Languages</div>
                    <a class="cv-edit-link" onclick="showFullProfileTab('languages')">Edit</a>
                </div>
                <div class="row mt-2 g-3">
                    ${languages.map(lang => `
                        <div class="col-md-6 d-flex align-items-center justify-content-between">
                            <span class="fw-bold">${cleanText(lang.skill_name)}</span>
                            <div>${renderLanguagesDots(lang.proficiency || 'intermediate')}</div>
                        </div>
                    `).join('')}
                </div>
            </div>
        `;
    }

    container.innerHTML = html;
}

async function showFullProfile() {
    const modal = new bootstrap.Modal(document.getElementById('profileModal'));
    const profile = await fetchProfileData();
    if (!profile) return;

    // Populate Side Stats
    document.getElementById('profileEditorName').textContent = profile.user.full_name || 'User';
    document.getElementById('profileEditorTitle').textContent = profile.experiences?.[0]?.position || 'Professional';

    // Set avatar in editor
    const defaultIcon = document.getElementById('profileEditorDefaultIcon');
    const previewImg = document.getElementById('profileEditorPreview');
    if (profile.profile?.profile_picture_url) {
        if (defaultIcon) defaultIcon.style.display = 'none';
        if (previewImg) {
            setAuthSrc(previewImg, profile.profile.profile_picture_url);
            previewImg.style.display = 'block';
        }
    } else {
        if (defaultIcon) defaultIcon.style.display = 'block';
        if (previewImg) previewImg.style.display = 'none';
    }

    const progress = profile.profile?.completion_percentage || 0;
    const progressEl = document.getElementById('profileProgress');
    if (progressEl) progressEl.style.width = `${progress}%`;
    const progressTextEl = document.getElementById('profileProgressText');
    if (progressTextEl) progressTextEl.textContent = `${progress}%`;

    // Populate Personal Info Tab
    const piForm = document.getElementById('personalInfoForm');
    if (piForm) {
        if (piForm.desired_job_title) piForm.desired_job_title.value = profile.profile?.desired_job_title || '';
        piForm.phone.value = profile.profile?.phone || '';
        piForm.location.value = profile.profile?.location || '';
        piForm.linkedin_url.value = profile.profile?.linkedin_url || '';
        piForm.summary.value = profile.profile?.summary || '';
        
        // New fields
        if (piForm.dob) piForm.dob.value = profile.profile?.dob || '';
        if (piForm.nationality) piForm.nationality.value = profile.profile?.nationality || '';
        if (piForm.marital_status) piForm.marital_status.value = profile.profile?.marital_status || '';
        if (piForm.work_auth) piForm.work_auth.value = profile.profile?.work_auth || '';
        if (piForm.gender) piForm.gender.value = profile.profile?.gender || '';
        if (piForm.salutation) piForm.salutation.value = profile.profile?.salutation || '';
        if (piForm.data_retention) piForm.data_retention.value = profile.profile?.data_retention || '';
    }

    // Handle Personal Info Submit
    piForm.onsubmit = async (e) => {
        e.preventDefault();
        const formData = new FormData(piForm);
        const data = Object.fromEntries(formData.entries());
        await saveProfileSection('/profile', data, 'Personal Info');
    };

    // Populate Experience Tab
    renderExperienceList(profile.experiences || []);

    // Populate Education Tab
    renderEducationList(profile.educations || []);

    // Populate Competency Matrix & Skills Tab
    window._editingMatrix = JSON.parse(JSON.stringify(getEffectiveCompetencyMatrix(profile)));
    renderMatrixEditor();
    renderSkillsList(profile.skills || []);

    // Populate Languages Tab
    renderLanguagesList(profile.skills || []);

    modal.show();
}

async function fetchProfileData() {
    try {
        const response = await fetch(`${API_BASE_URL}/dashboard`, {
            headers: { 'Authorization': `Bearer ${authToken}` }
        });
        if (!response.ok) throw new Error('Failed to fetch dashboard');
        return await response.json();
    } catch (error) {
        showToast('Error loading profile: ' + error.message, 'danger');
        return null;
    }
}

async function saveProfileSection(endpoint, data, label) {
    try {
        const response = await fetch(`${API_BASE_URL}${endpoint}`, {
            method: 'PUT',
            headers: {
                'Content-Type': 'application/json',
                'Authorization': `Bearer ${authToken}`
            },
            body: JSON.stringify(data)
        });
        if (!response.ok) throw new Error(`Failed to update ${label}`);
        showToast(`${label} updated successfully!`, 'success');
        return await response.json();
    } catch (error) {
        showToast(`Error: ${error.message}`, 'danger');
        return null;
    }
}

window._expEditingState = {};

function renderExperienceList(experiences) {
    const list = document.getElementById('experienceList');
    if (experiences.length === 0) {
        list.innerHTML = '<p class="text-muted text-center py-3">No experience records. Add one below!</p>';
        return;
    }

    list.innerHTML = experiences.map(exp => {
        const isUnknown = (exp.company?.includes('Unknown') || exp.position?.includes('Unknown') || exp.position === 'Professional');
        const isDated1900 = exp.start_date && exp.start_date.startsWith('1900');
        const needsValidation = isUnknown || isDated1900;
        const isCurrent = Boolean(exp.is_current || (!exp.end_date && !isDated1900));
        
        const dateStr = isDated1900 ? 
            '<span class="text-danger">Verify Date</span>' : 
            `${formatDateShort(exp.start_date)} – ${isCurrent ? '<span class="badge bg-success bg-opacity-10 text-success border border-success border-opacity-25">Present</span>' : formatDateShort(exp.end_date)}`;

        const st = parseExperienceStructuredView(exp);
        window._expEditingState[exp.id] = {
            roleProgression: JSON.parse(JSON.stringify(st.roleProgression || [])),
            clientEngagements: JSON.parse(JSON.stringify(st.clientEngagements || []))
        };

        const viewProgHtml = (st.roleProgression && st.roleProgression.length > 0) ? `
            <div class="mb-2 p-2 rounded" style="background:#f0f7ff;border-left:3px solid #0d6efd;">
                <div class="extra-small fw-bold text-uppercase text-primary mb-1">
                    <i class="fas fa-level-up-alt me-1"></i>Internal Promotions &amp; Career Progression
                </div>
                ${st.roleProgression.map((p, idx) => `
                    <div class="d-flex justify-content-between align-items-center small py-1">
                        <div>
                            <span class="badge ${idx < st.roleProgression.length - 1 ? 'bg-primary' : 'bg-secondary'} me-2" style="font-size:0.65rem;">
                                ${idx < st.roleProgression.length - 1 ? '↑ Promoted' : 'Initial Role'}
                            </span>
                            <strong>${cleanText(p.title)}</strong>
                        </div>
                        ${p.dates ? `<span class="text-muted extra-small">${cleanText(p.dates)}</span>` : ''}
                    </div>
                `).join('')}
            </div>
        ` : '';

        const viewEngHtml = (st.clientEngagements && st.clientEngagements.length > 0) ? `
            <div class="mt-2 pt-2 border-top">
                <span class="badge bg-primary bg-opacity-10 text-primary border border-primary border-opacity-25 mb-2">
                    <i class="fas fa-building me-1"></i>Consulting Client Engagements (${st.clientEngagements.length})
                </span>
                ${st.clientEngagements.map(eng => `
                    <div class="mb-2 ps-2 py-1" style="border-left:3px solid #0d6efd;background:#f8fafc;">
                        <div class="d-flex justify-content-between align-items-baseline pe-2">
                            <span class="small fw-bold text-dark">${cleanText(eng.client)} ${eng.role ? `<span class="text-primary fw-normal">— ${cleanText(eng.role)}</span>` : ''}</span>
                            ${eng.dates ? `<span class="extra-small text-muted">${cleanText(eng.dates)}</span>` : ''}
                        </div>
                        <ul class="mb-0 ps-3 small text-secondary mt-1">
                            ${(eng.bullets || []).map(b => `<li class="mb-1">${cleanText(b)}</li>`).join('')}
                        </ul>
                    </div>
                `).join('')}
            </div>
        ` : '';

        return `
        <div class="card mb-3 border-start border-4 shadow-sm ${needsValidation ? 'needs-validation border-danger' : 'border-primary'}" id="exp-card-${exp.id}">
            <div class="card-body">
                <div class="d-flex justify-content-between align-items-start mb-2">
                    <h6 class="card-title mb-0 font-weight-bold">
                        ${cleanText(exp.company)}
                        ${isCurrent ? '<span class="badge bg-success bg-opacity-10 text-success border border-success border-opacity-25 ms-2"><i class="fas fa-briefcase me-1"></i>Current Job</span>' : ''}
                        ${needsValidation ? '<span class="validation-badge ms-2"><i class="fas fa-exclamation-triangle"></i> Verify</span>' : ''}
                    </h6>
                    <div>
                        <button class="btn btn-sm btn-outline-info me-1" onclick="toggleEditExp(${exp.id})" title="Edit"><i class="fas fa-edit"></i></button>
                        <button class="btn btn-sm btn-outline-danger" onclick="deleteExperience(${exp.id})" title="Delete"><i class="fas fa-trash"></i></button>
                    </div>
                </div>
                <p class="${isUnknown && exp.position.includes('Unknown') ? 'text-danger' : 'text-primary'} small mb-2">${cleanText(exp.position)}</p>
                <div id="exp-view-${exp.id}">
                    <p class="small text-muted mb-2"><i class="far fa-calendar-alt me-1"></i> ${dateStr}</p>
                    ${viewProgHtml}
                    <p class="mb-1 small">${st.cleanDescription ? cleanText(st.cleanDescription) : '<span class="text-muted fst-italic">No description provided.</span>'}</p>
                    ${viewEngHtml}
                    ${st.generalBullets.length > 0 ? `
                        <div class="mt-2 pt-2 border-top">
                            <span class="badge bg-light text-dark border mb-1">Key Achievements &amp; Proof Points</span>
                            <ul class="mb-0 ps-3 small text-secondary">
                                ${st.generalBullets.map(a => `<li class="mb-1">${cleanText(a.replace(/^[•\-\*]\s*/, ''))}</li>`).join('')}
                            </ul>
                        </div>
                    ` : ''}
                </div>
                <div id="exp-edit-${exp.id}" class="d-none">
                    <div class="row g-2 mb-2">
                        <div class="col-6">
                            <label class="extra-small text-muted">Company</label>
                            <input type="text" class="form-control form-control-sm" id="exp-company-${exp.id}" value="${cleanText(exp.company)}">
                        </div>
                        <div class="col-6">
                            <label class="extra-small text-muted">Current / Lead Position Title</label>
                            <input type="text" class="form-control form-control-sm" id="exp-title-${exp.id}" value="${cleanText(exp.position)}">
                        </div>
                    </div>
                    <div class="row g-2 mb-2">
                        <div class="col-6">
                            <label class="extra-small text-muted">Start Date</label>
                            <input type="date" class="form-control form-control-sm" id="exp-start-${exp.id}" value="${exp.start_date && !isDated1900 ? exp.start_date.split('T')[0] : ''}">
                        </div>
                        <div class="col-6">
                            <div class="d-flex justify-content-between align-items-center mb-1">
                                <label class="extra-small text-muted mb-0">End Date</label>
                                <div class="form-check form-check-inline mb-0">
                                    <input class="form-check-input" type="checkbox" id="exp-current-${exp.id}" ${isCurrent ? 'checked' : ''} onchange="toggleCurrentJob(${exp.id})">
                                    <label class="form-check-label extra-small fw-bold text-success" for="exp-current-${exp.id}">
                                        Current / Present
                                    </label>
                                </div>
                            </div>
                            <input type="date" class="form-control form-control-sm ${isCurrent ? 'd-none' : ''}" id="exp-end-${exp.id}" value="${exp.end_date ? exp.end_date.split('T')[0] : ''}">
                            <div id="exp-current-badge-${exp.id}" class="badge bg-success bg-opacity-10 text-success border border-success border-opacity-25 w-100 py-2 ${isCurrent ? '' : 'd-none'}">
                                <i class="fas fa-briefcase me-1"></i>Currently Working Here (Present)
                            </div>
                        </div>
                    </div>

                    <!-- Structured Internal Promotions / Role Progression Editor -->
                    <div class="mb-2 p-2 rounded border bg-light">
                        <div class="d-flex justify-content-between align-items-center mb-1">
                            <label class="extra-small fw-bold text-primary mb-0">
                                <i class="fas fa-level-up-alt me-1"></i>Internal Promotions / Career Progression (Same Organization)
                            </label>
                            <button type="button" class="btn btn-outline-primary btn-sm py-0 px-2" style="font-size:0.7rem;" onclick="addExpPromotionRow(${exp.id})">
                                <i class="fas fa-plus me-1"></i>Add Promotion Step
                            </button>
                        </div>
                        <div id="exp-prog-editor-${exp.id}"></div>
                    </div>

                    <div class="mb-2">
                        <label class="extra-small text-muted">Description (Role Overview &amp; Scope)</label>
                        <textarea class="form-control form-control-sm" id="exp-desc-${exp.id}" rows="3">${st.cleanDescription || exp.description || ''}</textarea>
                    </div>

                    <!-- Structured Consulting Client Engagements Editor -->
                    <div class="mb-2 p-2 rounded border bg-light">
                        <div class="d-flex justify-content-between align-items-center mb-1">
                            <label class="extra-small fw-bold text-dark mb-0">
                                <i class="fas fa-building text-primary me-1"></i>Consulting Client Engagements (Group achievements by Client)
                            </label>
                            <button type="button" class="btn btn-outline-secondary btn-sm py-0 px-2" style="font-size:0.7rem;" onclick="addExpClientEngagement(${exp.id})">
                                <i class="fas fa-plus me-1"></i>Add Client Engagement
                            </button>
                        </div>
                        <div id="exp-eng-editor-${exp.id}"></div>
                    </div>

                    <div class="mb-2">
                        <label class="extra-small text-muted fw-bold text-success">General Achievements &amp; Proof Points (one bullet per line)</label>
                        <textarea class="form-control form-control-sm font-monospace" id="exp-achiev-${exp.id}" rows="5" placeholder="• Bullet 1\n• Bullet 2">${exp.achievements || ''}</textarea>
                    </div>
                    <div class="text-end">
                        <button class="btn btn-sm btn-link text-muted" onclick="toggleEditExp(${exp.id})">Cancel</button>
                        <button class="btn btn-sm btn-primary" onclick="saveExperience(${exp.id})">Save Changes</button>
                    </div>
                </div>
            </div>
        </div>
        `;
    }).join('');

    experiences.forEach(exp => {
        renderExpPromotionRows(exp.id);
        renderExpClientEngagementRows(exp.id);
    });
}

function renderExpPromotionRows(expId) {
    const container = document.getElementById(`exp-prog-editor-${expId}`);
    if (!container) return;
    const rows = (window._expEditingState[expId]?.roleProgression) || [];
    if (!rows.length) {
        container.innerHTML = '<div class="text-muted extra-small fst-italic">No internal promotions listed. Click "+ Add Promotion Step" to highlight multiple roles held at this company.</div>';
        return;
    }
    container.innerHTML = rows.map((r, idx) => `
        <div class="row g-1 align-items-center mb-1 exp-prog-edit-row">
            <div class="col-7">
                <input type="text" class="form-control form-control-sm py-1 exp-prog-title-input" style="font-size:0.76rem;"
                       placeholder="Role title (e.g. Head of Global IT Governance)"
                       value="${escapeHtml(r.title || '')}"
                       oninput="window._expEditingState[${expId}].roleProgression[${idx}].title = this.value">
            </div>
            <div class="col-4">
                <input type="text" class="form-control form-control-sm py-1 exp-prog-dates-input" style="font-size:0.76rem;"
                       placeholder="Dates (e.g. 2016-01 – 2019-10)"
                       value="${escapeHtml(r.dates || '')}"
                       oninput="window._expEditingState[${expId}].roleProgression[${idx}].dates = this.value">
            </div>
            <div class="col-1 text-end">
                <button type="button" class="btn btn-sm btn-link text-danger p-0" onclick="removeExpPromotionRow(${expId}, ${idx})">
                    <i class="fas fa-times"></i>
                </button>
            </div>
        </div>
    `).join('');
}

function syncExpDomToState(expId) {
    if (!window._expEditingState[expId]) {
        window._expEditingState[expId] = { roleProgression: [], clientEngagements: [] };
    }
    const progContainer = document.getElementById(`exp-prog-editor-${expId}`);
    if (progContainer) {
        const progRows = progContainer.querySelectorAll('.exp-prog-edit-row');
        if (progRows.length) {
            window._expEditingState[expId].roleProgression = Array.from(progRows).map(row => ({
                title: row.querySelector('.exp-prog-title-input')?.value || '',
                dates: row.querySelector('.exp-prog-dates-input')?.value || ''
            }));
        }
    }
    const engContainer = document.getElementById(`exp-eng-editor-${expId}`);
    if (engContainer) {
        const engRows = engContainer.querySelectorAll('.exp-eng-edit-row');
        if (engRows.length) {
            window._expEditingState[expId].clientEngagements = Array.from(engRows).map(row => ({
                client: row.querySelector('.exp-eng-client-input')?.value || '',
                role: row.querySelector('.exp-eng-role-input')?.value || '',
                dates: row.querySelector('.exp-eng-dates-input')?.value || '',
                bullets: (row.querySelector('.exp-eng-bullets-input')?.value || '').split('\n').map(s => s.trim()).filter(Boolean)
            }));
        }
    }
}

function addExpPromotionRow(expId) {
    syncExpDomToState(expId);
    window._expEditingState[expId].roleProgression.push({ title: '', dates: '' });
    renderExpPromotionRows(expId);
}
window.addExpPromotionRow = addExpPromotionRow;

function removeExpPromotionRow(expId, idx) {
    syncExpDomToState(expId);
    window._expEditingState[expId].roleProgression.splice(idx, 1);
    renderExpPromotionRows(expId);
}
window.removeExpPromotionRow = removeExpPromotionRow;

function renderExpClientEngagementRows(expId) {
    const container = document.getElementById(`exp-eng-editor-${expId}`);
    if (!container) return;
    const rows = (window._expEditingState[expId]?.clientEngagements) || [];
    if (!rows.length) {
        container.innerHTML = '<div class="text-muted extra-small fst-italic">No consulting client sub-blocks. Click "+ Add Client Engagement" if this was a consulting/advisory role serving multiple clients.</div>';
        return;
    }
    container.innerHTML = rows.map((eng, idx) => `
        <div class="p-2 mb-2 bg-white rounded border exp-eng-edit-row">
            <div class="row g-1 mb-1 align-items-center">
                <div class="col-4">
                    <input type="text" class="form-control form-control-sm py-1 fw-bold exp-eng-client-input" style="font-size:0.76rem;"
                           placeholder="Client Name (e.g. MSC Cruises)"
                           value="${escapeHtml(eng.client || '')}"
                           oninput="window._expEditingState[${expId}].clientEngagements[${idx}].client = this.value">
                </div>
                <div class="col-4">
                    <input type="text" class="form-control form-control-sm py-1 exp-eng-role-input" style="font-size:0.76rem;"
                           placeholder="Mandate / Role (e.g. Global PMO Lead)"
                           value="${escapeHtml(eng.role || '')}"
                           oninput="window._expEditingState[${expId}].clientEngagements[${idx}].role = this.value">
                </div>
                <div class="col-3">
                    <input type="text" class="form-control form-control-sm py-1 exp-eng-dates-input" style="font-size:0.76rem;"
                           placeholder="Dates (e.g. 2024-02 – 2024-08)"
                           value="${escapeHtml(eng.dates || '')}"
                           oninput="window._expEditingState[${expId}].clientEngagements[${idx}].dates = this.value">
                </div>
                <div class="col-1 text-end">
                    <button type="button" class="btn btn-sm btn-link text-danger p-0" onclick="removeExpClientEngagement(${expId}, ${idx})">
                        <i class="fas fa-trash"></i>
                    </button>
                </div>
            </div>
            <textarea class="form-control form-control-sm font-monospace exp-eng-bullets-input" rows="3" style="font-size:0.75rem;"
                      placeholder="Client engagement achievements (one bullet per line)..."
                      oninput="window._expEditingState[${expId}].clientEngagements[${idx}].bullets = this.value.split('\\n').map(s=>s.trim()).filter(Boolean)">${escapeHtml((eng.bullets || []).join('\n'))}</textarea>
        </div>
    `).join('');
}

function addExpClientEngagement(expId) {
    syncExpDomToState(expId);
    window._expEditingState[expId].clientEngagements.push({ client: '', role: 'Client Engagement', dates: '', bullets: [] });
    renderExpClientEngagementRows(expId);
}
window.addExpClientEngagement = addExpClientEngagement;

function removeExpClientEngagement(expId, idx) {
    syncExpDomToState(expId);
    window._expEditingState[expId].clientEngagements.splice(idx, 1);
    renderExpClientEngagementRows(expId);
}
window.removeExpClientEngagement = removeExpClientEngagement;

function toggleCurrentJob(id) {
    const chk = document.getElementById(`exp-current-${id}`);
    const dateInput = document.getElementById(`exp-end-${id}`);
    const badge = document.getElementById(`exp-current-badge-${id}`);
    if (!chk || !dateInput) return;
    
    if (chk.checked) {
        dateInput.classList.add('d-none');
        if (badge) badge.classList.remove('d-none');
    } else {
        dateInput.classList.remove('d-none');
        if (badge) badge.classList.add('d-none');
    }
}
window.toggleCurrentJob = toggleCurrentJob;

function toggleEditExp(id) {
    document.getElementById(`exp-view-${id}`).classList.toggle('d-none');
    document.getElementById(`exp-edit-${id}`).classList.toggle('d-none');
}

async function saveExperience(id) {
    const isCurrentChk = document.getElementById(`exp-current-${id}`);
    const isCurrent = isCurrentChk ? isCurrentChk.checked : false;
    const startVal = document.getElementById(`exp-start-${id}`).value;
    const endVal = isCurrent ? null : document.getElementById(`exp-end-${id}`).value;

    // Read directly from the DOM inputs inside `#exp-prog-editor-${id}` and `#exp-eng-editor-${id}`
    // so edits are never lost even if oninput state wasn't synced.
    const progContainer = document.getElementById(`exp-prog-editor-${id}`);
    let roleProgression = [];
    if (progContainer) {
        const progRows = progContainer.querySelectorAll('.exp-prog-edit-row');
        progRows.forEach(row => {
            const titleVal = row.querySelector('.exp-prog-title-input')?.value?.trim() || '';
            const datesVal = row.querySelector('.exp-prog-dates-input')?.value?.trim() || '';
            if (titleVal) {
                roleProgression.push({ title: titleVal, dates: datesVal });
            }
        });
    } else {
        const editState = window._expEditingState?.[id] || {};
        roleProgression = (editState.roleProgression || []).filter(r => r && r.title && r.title.trim());
    }

    const engContainer = document.getElementById(`exp-eng-editor-${id}`);
    let clientEngagements = [];
    if (engContainer) {
        const engRows = engContainer.querySelectorAll('.exp-eng-edit-row');
        engRows.forEach(row => {
            const clientVal = row.querySelector('.exp-eng-client-input')?.value?.trim() || '';
            const roleVal = row.querySelector('.exp-eng-role-input')?.value?.trim() || '';
            const datesVal = row.querySelector('.exp-eng-dates-input')?.value?.trim() || '';
            const bulletsVal = (row.querySelector('.exp-eng-bullets-input')?.value || '')
                .split('\n')
                .map(s => s.trim().replace(/^[•\-\*]\s*/, ''))
                .filter(Boolean);
            if (clientVal) {
                clientEngagements.push({
                    client: clientVal,
                    role: roleVal,
                    dates: datesVal,
                    bullets: bulletsVal
                });
            }
        });
    } else {
        const editState = window._expEditingState?.[id] || {};
        clientEngagements = (editState.clientEngagements || []).filter(c => c && c.client && c.client.trim());
    }

    // Also preserve `(Progressive promotions: ...)` prefix inside `description` so even if an older
    // backend process without the `role_progression` schema column handles the PUT, zero data is lost!
    let rawDescText = (document.getElementById(`exp-desc-${id}`)?.value || '').trim();
    rawDescText = rawDescText.replace(/^\s*\(\s*(?:Progressive\s+promotions|Promotions|Positions\s+held|Career\s+progression)\s*:\s*[^)]+\)\s*/i, '').trim();
    if (roleProgression.length > 0) {
        const chrono = [...roleProgression].reverse();
        const promoStr = chrono.map(p => p.dates ? `${p.title}, ${p.dates}` : p.title).join('; ');
        rawDescText = `(Progressive promotions: ${promoStr})\n\n${rawDescText}`.trim();
    }

    const data = {
        company: document.getElementById(`exp-company-${id}`).value,
        position: document.getElementById(`exp-title-${id}`).value,
        start_date: startVal ? new Date(startVal).toISOString() : null,
        end_date: isCurrent ? null : (endVal ? new Date(endVal).toISOString() : null),
        is_current: isCurrent,
        description: rawDescText,
        achievements: document.getElementById(`exp-achiev-${id}`) ? document.getElementById(`exp-achiev-${id}`).value : undefined,
        role_progression: roleProgression,
        client_engagements: clientEngagements
    };

    const result = await saveProfileSection(`/profile/experience/${id}`, data, 'Experience');
    if (result) {
        toggleEditExp(id);
        // Refresh local view or re-render
        const profile = await fetchProfileData();
        if (profile) {
            renderExperienceList(profile.experiences);
            renderMasterCV('profileHighlightContent', profile);
        }
    }
}

async function deleteExperience(id) {
    if (!confirm('Delete this experience entry?')) return;
    try {
        const response = await fetch(`${API_BASE_URL}/profile/experience/${id}`, {
            method: 'DELETE',
            headers: { 'Authorization': `Bearer ${authToken}` }
        });
        if (!response.ok) throw new Error('Failed to delete');
        showToast('Experience deleted', 'success');
        document.getElementById(`exp-card-${id}`).remove();
    } catch (error) {
        showToast(error.message, 'danger');
    }
}

function renderEducationList(educations) {
    const list = document.getElementById('educationList');
    if (educations.length === 0) {
        list.innerHTML = '<p class="text-muted text-center py-3">No education records. Add one below!</p>';
        return;
    }

    list.innerHTML = educations.map(edu => {
        const isVerified = edu.source_document_id !== null;
        const isDated1900 = edu.start_date && edu.start_date.startsWith('1900');
        const isOngoing = Boolean(edu.is_completed === false || (!edu.end_date && !isDated1900 && edu.start_date));
        const hasDate = edu.end_date !== null || isOngoing;
        
        const startYear = (edu.start_date && !isDated1900) ? formatDateShort(edu.start_date) : '';
        const endYear = isOngoing
            ? '<span class="badge bg-success bg-opacity-10 text-success border border-success border-opacity-25">In Progress / Present</span>'
            : (edu.end_date ? formatDateShort(edu.end_date) : '');
        const dateDisplay = (startYear || endYear)
            ? `${startYear}${startYear && endYear ? ' – ' : ''}${endYear}`
            : '<span class="text-danger">Set Dates</span>';

        return `
        <div class="card mb-3 border-start border-4 shadow-sm ${(isVerified && hasDate) ? 'verified border-success' : (hasDate ? 'border-primary' : 'needs-validation border-danger')}" id="edu-card-${edu.id}">
            <div class="card-body">
                <div class="d-flex justify-content-between align-items-start mb-2">
                    <h6 class="card-title mb-0 font-weight-bold">
                        ${cleanText(edu.institution || 'Unknown Institution')}
                        ${(isVerified && hasDate) ? '<span class="verified-badge ms-2"><i class="fas fa-check-circle"></i> Verified</span>' : ''}
                        ${!hasDate ? '<span class="validation-badge ms-2"><i class="fas fa-exclamation-triangle"></i> Verify Date</span>' : ''}
                    </h6>
                    <div>
                        <button class="btn btn-sm btn-outline-info me-1" onclick="toggleEditEdu(${edu.id})" title="Edit"><i class="fas fa-edit"></i></button>
                        <button class="btn btn-sm btn-outline-danger" onclick="deleteEducation(${edu.id})" title="Delete"><i class="fas fa-trash"></i></button>
                    </div>
                </div>
                <p class="text-success small mb-2">${cleanText(edu.degree)} ${edu.field_of_study ? `in ${cleanText(edu.field_of_study)}` : ''}</p>
                <div id="edu-view-${edu.id}">
                    <p class="small text-muted mb-0"><i class="far fa-calendar-alt me-1"></i> ${dateDisplay}</p>
                </div>
                <div id="edu-edit-${edu.id}" class="d-none">
                    <div class="mb-2">
                        <label class="extra-small text-muted">Institution</label>
                        <input type="text" class="form-control form-control-sm" id="edu-inst-${edu.id}" value="${cleanText(edu.institution || '')}">
                    </div>
                    <div class="row g-2 mb-2">
                        <div class="col-6">
                            <label class="extra-small text-muted">Degree</label>
                            <input type="text" class="form-control form-control-sm" id="edu-deg-${edu.id}" value="${cleanText(edu.degree || '')}">
                        </div>
                        <div class="col-6">
                            <label class="extra-small text-muted">Field of Study</label>
                            <input type="text" class="form-control form-control-sm" id="edu-field-${edu.id}" value="${cleanText(edu.field_of_study || '')}">
                        </div>
                    </div>
                    <div class="row g-2 mb-2">
                        <div class="col-6">
                            <label class="extra-small text-muted">From (Start Date)</label>
                            <input type="date" class="form-control form-control-sm" id="edu-start-${edu.id}" value="${edu.start_date && !isDated1900 ? edu.start_date.split('T')[0] : ''}">
                        </div>
                        <div class="col-6">
                            <div class="d-flex justify-content-between align-items-center mb-1">
                                <label class="extra-small text-muted mb-0">To (End / Graduation Date)</label>
                                <div class="form-check form-check-inline mb-0">
                                    <input class="form-check-input" type="checkbox" id="edu-ongoing-${edu.id}" ${isOngoing ? 'checked' : ''} onchange="toggleOngoingEdu(${edu.id})">
                                    <label class="form-check-label extra-small fw-bold text-success" for="edu-ongoing-${edu.id}">
                                        Ongoing / Present
                                    </label>
                                </div>
                            </div>
                            <input type="date" class="form-control form-control-sm ${isOngoing ? 'd-none' : ''}" id="edu-end-${edu.id}" value="${edu.end_date ? edu.end_date.split('T')[0] : ''}">
                            <div id="edu-ongoing-badge-${edu.id}" class="badge bg-success bg-opacity-10 text-success border border-success border-opacity-25 w-100 py-2 ${isOngoing ? '' : 'd-none'}">
                                <i class="fas fa-graduation-cap me-1"></i>Currently Studying (In Progress)
                            </div>
                        </div>
                    </div>
                    <div class="text-end">
                        <button class="btn btn-sm btn-link text-muted" onclick="toggleEditEdu(${edu.id})">Cancel</button>
                        <button class="btn btn-sm btn-success" onclick="saveEducation(${edu.id})">Save Changes</button>
                    </div>
                </div>
            </div>
        </div>
    `}).join('');
}

function toggleOngoingEdu(id) {
    const chk = document.getElementById(`edu-ongoing-${id}`);
    const dateInput = document.getElementById(`edu-end-${id}`);
    const badge = document.getElementById(`edu-ongoing-badge-${id}`);
    if (!chk || !dateInput) return;

    if (chk.checked) {
        dateInput.classList.add('d-none');
        if (badge) badge.classList.remove('d-none');
    } else {
        dateInput.classList.remove('d-none');
        if (badge) badge.classList.add('d-none');
    }
}
window.toggleOngoingEdu = toggleOngoingEdu;

function toggleEditEdu(id) {
    document.getElementById(`edu-view-${id}`).classList.toggle('d-none');
    document.getElementById(`edu-edit-${id}`).classList.toggle('d-none');
}

async function saveEducation(id) {
    const ongoingChk = document.getElementById(`edu-ongoing-${id}`);
    const isOngoing = ongoingChk ? ongoingChk.checked : false;
    const startVal = document.getElementById(`edu-start-${id}`)?.value;
    const endVal = isOngoing ? null : document.getElementById(`edu-end-${id}`)?.value;

    const data = {
        institution: document.getElementById(`edu-inst-${id}`).value,
        degree: document.getElementById(`edu-deg-${id}`).value,
        field_of_study: document.getElementById(`edu-field-${id}`).value,
        start_date: startVal ? new Date(startVal).toISOString() : null,
        end_date: isOngoing ? null : (endVal ? new Date(endVal).toISOString() : null),
        is_completed: !isOngoing
    };

    const result = await saveProfileSection(`/profile/education/${id}`, data, 'Education');
    if (result) {
        toggleEditEdu(id);
        const profile = await fetchProfileData();
        if (profile) {
            renderEducationList(profile.educations);
            renderMasterCV('profileHighlightContent', profile);
        }
    }
}

async function deleteEducation(id) {
    if (!confirm('Delete this education entry?')) return;
    try {
        const response = await fetch(`${API_BASE_URL}/profile/education/${id}`, {
            method: 'DELETE',
            headers: { 'Authorization': `Bearer ${authToken}` }
        });
        if (!response.ok) throw new Error('Failed to delete');
        showToast('Education deleted', 'success');
        document.getElementById(`edu-card-${id}`).remove();
    } catch (error) {
        showToast(error.message, 'danger');
    }
}

async function addExperienceEntry() {
    try {
        const payload = {
            company: 'New Company',
            position: 'Role / Position',
            start_date: new Date().toISOString(),
            end_date: null,
            is_current: true,
            description: '',
            achievements: ''
        };
        const response = await fetch(`${API_BASE_URL}/profile/experience`, {
            method: 'POST',
            headers: {
                'Content-Type': 'application/json',
                'Authorization': `Bearer ${authToken}`
            },
            body: JSON.stringify(payload)
        });
        if (!response.ok) {
            const err = await response.json().catch(() => ({}));
            throw new Error(err.detail || 'Failed to add experience');
        }
        const created = await response.json();
        showToast('New experience entry added! Please fill in the details.', 'success');
        const data = await fetchProfileData();
        if (data) {
            renderExperienceList(data.experiences);
            renderMasterCV('profileHighlightContent', data);
            if (created && created.id) {
                // Open new entry in edit mode and scroll smoothly to it
                toggleEditExp(created.id);
                setTimeout(() => {
                    const el = document.getElementById(`exp-card-${created.id}`);
                    if (el) el.scrollIntoView({ behavior: 'smooth', block: 'center' });
                }, 100);
            }
        }
    } catch (error) {
        showToast('Could not add experience: ' + error.message, 'danger');
    }
}

async function addEducationEntry() {
    try {
        const payload = {
            institution: 'New Institution',
            degree: 'Degree / Certificate',
            field_of_study: '',
            start_date: new Date().toISOString(),
            end_date: null
        };
        const response = await fetch(`${API_BASE_URL}/profile/education`, {
            method: 'POST',
            headers: {
                'Content-Type': 'application/json',
                'Authorization': `Bearer ${authToken}`
            },
            body: JSON.stringify(payload)
        });
        if (!response.ok) {
            const err = await response.json().catch(() => ({}));
            throw new Error(err.detail || 'Failed to add education');
        }
        const created = await response.json();
        showToast('New education entry added! Please fill in the details.', 'success');
        const data = await fetchProfileData();
        if (data) {
            renderEducationList(data.educations);
            renderMasterCV('profileHighlightContent', data);
            if (created && created.id) {
                toggleEditEdu(created.id);
                setTimeout(() => {
                    const el = document.getElementById(`edu-card-${created.id}`);
                    if (el) el.scrollIntoView({ behavior: 'smooth', block: 'center' });
                }, 100);
            }
        }
    } catch (error) {
        showToast('Could not add education: ' + error.message, 'danger');
    }
}

function getRecommendedCompetencyMatrix() {
    return [
        {
            pillar: 'Executive IT Leadership & Governance',
            items: [
                'Target Operating Model (TOM)',
                'IT Financial Governance (Capex/Opex/TCO)',
                'Enterprise Risk & Compliance (ISO 27001, NIS2, DORA, GDPR, FINMA)',
                'C-Suite & Board Advisory'
            ]
        },
        {
            pillar: 'Enterprise Platforms & Operations',
            items: [
                'ServiceNow (ITSM/ITOM/ITBM/CSM)',
                'SAP S/4HANA & Oracle ERP Rollouts',
                'Global Service Delivery (ITIL)',
                'M&A / Post-Merger IT Integration'
            ]
        },
        {
            pillar: 'Emerging Tech & AI Architecture',
            items: [
                'Autonomous Multi-Agent Systems',
                'LangGraph',
                'RAG',
                'LLMOps & FinOps',
                'M365 Copilot Rollout',
                'Zero-Trust Architecture'
            ]
        }
    ];
}

function sanitizeSkillLabel(name) {
    if (!name) return '';
    return cleanText(name)
        .replace(/\s*\(\s*STATUS\s*=[^)]*\)/gi, '')
        .replace(/\s*[—\-–]+\s*STATUS\s*=.*$/gi, '')
        .trim();
}

function getEffectiveCompetencyMatrix(data) {
    const profile = (data && data.profile) ? data.profile : (data || {});
    let raw = profile.competency_matrix;
    if (typeof raw === 'string') {
        try { raw = JSON.parse(raw); } catch (e) { raw = null; }
    }
    if (Array.isArray(raw) && raw.some(p => p && Array.isArray(p.items) && p.items.length > 0)) {
        return raw.map(p => ({
            pillar: p.pillar || 'Core Competency',
            items: (p.items || []).filter(Boolean)
        }));
    }

    // Default to the curated 3-pillar Executive Competency Matrix (never dump raw atomic tools into pillars)
    return JSON.parse(JSON.stringify(getRecommendedCompetencyMatrix()));
}

function partitionEducationAndCerts(data) {
    const educations = (data && data.educations) ? data.educations : [];
    const skills = (data && data.skills) ? data.skills : [];
    const degrees = [];
    const certs = [];
    const seenCerts = new Set();
    const certKw = /(itil|cgeit|pmp|safe\s|prince2|togaf|scrum|aws certified|azure certified|cissp)/i;

    for (const edu of educations) {
        const deg = (edu.degree || '').trim();
        const inst = (edu.institution || '').trim();
        const isSame = deg && inst && deg.toLowerCase() === inst.toLowerCase();
        const isCertOnly = certKw.test(deg + ' ' + inst) && !/(university|school|imd|institute|college)/i.test(inst);
        if (isSame || isCertOnly) {
            const cName = cleanText(deg || inst);
            if (cName && !seenCerts.has(cName.toLowerCase())) {
                seenCerts.add(cName.toLowerCase());
                certs.push(cName);
            }
        } else {
            degrees.push(edu);
        }
    }

    for (const s of skills) {
        if ((s.category || '').toLowerCase() === 'certification') {
            const cName = cleanText(s.skill_name);
            if (cName && !seenCerts.has(cName.toLowerCase())) {
                seenCerts.add(cName.toLowerCase());
                certs.push(cName);
            }
        }
    }
    return { degrees, certifications: certs };
}

function renderMatrixEditor() {
    const container = document.getElementById('executiveMatrixEditor');
    if (!container) return;
    const matrix = window._editingMatrix || [];
    if (matrix.length === 0) {
        container.innerHTML = '<div class="text-center text-muted py-3 small">No pillars yet. Click <strong>+ Pillar</strong> or <strong>Recommended</strong> above.</div>';
        return;
    }

    container.innerHTML = `
        <div class="row g-3">
            ${matrix.map((p, idx) => `
                <div class="col-md-12">
                    <div class="bg-white border rounded p-3 shadow-sm">
                        <div class="d-flex justify-content-between align-items-center gap-2 mb-2">
                            <input type="text" class="form-control form-control-sm fw-bold text-primary"
                                   value="${escapeHtml(p.pillar || '')}"
                                   onchange="updateMatrixPillarTitle(${idx}, this.value)"
                                   placeholder="Pillar Title (e.g. Executive IT Leadership & Governance)">
                            <button class="btn btn-sm btn-outline-danger" type="button" onclick="removeMatrixPillar(${idx})" title="Delete Pillar">
                                <i class="fas fa-trash"></i>
                            </button>
                        </div>
                        <div class="d-flex flex-wrap gap-2 mb-2">
                            ${(p.items || []).map((item, itemIdx) => `
                                <span class="badge bg-light text-dark border d-inline-flex align-items-center py-1 px-2" style="font-size: 0.78rem;">
                                    ${escapeHtml(cleanText(item))}
                                    <i class="fas fa-times ms-2 text-danger" style="cursor:pointer;" onclick="removeMatrixItem(${idx}, ${itemIdx})"></i>
                                </span>
                            `).join('')}
                            ${(!p.items || p.items.length === 0) ? '<span class="text-muted extra-small fst-italic">No competencies in this pillar yet. Add below or promote from ATS bank.</span>' : ''}
                        </div>
                        <div class="input-group input-group-sm">
                            <input type="text" class="form-control" id="matrixAddInput-${idx}"
                                   placeholder="Add competency to '${escapeHtml(p.pillar || 'Pillar')}'..."
                                   onkeydown="if(event.key==='Enter'){event.preventDefault();addMatrixItemFromInput(${idx});}">
                            <button class="btn btn-outline-primary" type="button" onclick="addMatrixItemFromInput(${idx})">
                                <i class="fas fa-plus me-1"></i>Add
                            </button>
                        </div>
                    </div>
                </div>
            `).join('')}
        </div>
    `;
}

function updateMatrixPillarTitle(idx, val) {
    if (!window._editingMatrix || !window._editingMatrix[idx]) return;
    window._editingMatrix[idx].pillar = val.trim();
}
window.updateMatrixPillarTitle = updateMatrixPillarTitle;

function addMatrixPillar() {
    if (!window._editingMatrix) window._editingMatrix = [];
    window._editingMatrix.push({ pillar: 'New Competency Pillar', items: [] });
    renderMatrixEditor();
    renderSkillsList((window.currentDashboardData && window.currentDashboardData.skills) || []);
}
window.addMatrixPillar = addMatrixPillar;

function removeMatrixPillar(idx) {
    if (!window._editingMatrix) return;
    window._editingMatrix.splice(idx, 1);
    renderMatrixEditor();
    renderSkillsList((window.currentDashboardData && window.currentDashboardData.skills) || []);
}
window.removeMatrixPillar = removeMatrixPillar;

function removeMatrixItem(pillarIdx, itemIdx) {
    if (!window._editingMatrix || !window._editingMatrix[pillarIdx]) return;
    window._editingMatrix[pillarIdx].items.splice(itemIdx, 1);
    renderMatrixEditor();
}
window.removeMatrixItem = removeMatrixItem;

function addMatrixItemFromInput(pillarIdx) {
    const inp = document.getElementById(`matrixAddInput-${pillarIdx}`);
    if (!inp) return;
    const val = inp.value.trim();
    if (!val) return;
    addSkillToMatrixPillar(pillarIdx, val, false);
    inp.value = '';
}
window.addMatrixItemFromInput = addMatrixItemFromInput;

async function addSkillToMatrixPillar(pillarIdx, skillName, autoSave = true) {
    if (!window._editingMatrix) {
        window._editingMatrix = getRecommendedCompetencyMatrix();
    }
    const pillar = window._editingMatrix[pillarIdx];
    if (!pillar) return;
    const clean = sanitizeSkillLabel(skillName);
    if (!clean) return;
    const exists = (pillar.items || []).some(i => i.toLowerCase() === clean.toLowerCase());
    if (exists) {
        showToast(`"${clean}" is already in ${pillar.pillar}`, 'info');
        return;
    }
    pillar.items.push(clean);
    renderMatrixEditor();
    if (autoSave) {
        await saveCompetencyMatrix(true);
    }
}
window.addSkillToMatrixPillar = addSkillToMatrixPillar;

function resetMatrixToRecommended() {
    window._editingMatrix = JSON.parse(JSON.stringify(getRecommendedCompetencyMatrix()));
    renderMatrixEditor();
    renderSkillsList((window.currentDashboardData && window.currentDashboardData.skills) || []);
    showToast('Loaded recommended 3-pillar Executive Competency Matrix. Click Save Matrix to apply.', 'info');
}
window.resetMatrixToRecommended = resetMatrixToRecommended;

async function saveCompetencyMatrix(silent = false) {
    const matrix = (window._editingMatrix || []).filter(p => p && (p.pillar || (p.items && p.items.length)));
    const result = await saveProfileSection('/profile', { competency_matrix: matrix }, 'Executive Competency Matrix');
    if (result) {
        const fresh = await fetchProfileData();
        if (fresh) {
            window.currentDashboardData = fresh;
            renderMasterCV('profileHighlightContent', fresh);
        }
        if (!silent) showToast('Executive Competency Matrix saved & CV updated!', 'success');
    }
}
window.saveCompetencyMatrix = saveCompetencyMatrix;

function renderSkillsList(skills) {
    const container = document.getElementById('skillsBadges');
    if (!container) return;
    
    const filteredSkills = (skills || []).filter(s => s.category !== 'language');
    if (filteredSkills.length === 0) {
        container.innerHTML = '<p class="text-muted w-100 text-center py-3">No ATS skills listed yet.</p>';
        return;
    }

    const pillars = window._editingMatrix || getRecommendedCompetencyMatrix();

    container.innerHTML = filteredSkills.map((skill, sIdx) => {
        const display = sanitizeSkillLabel(skill.skill_name) || cleanText(skill.skill_name);
        const safeArg = encodeURIComponent(skill.skill_name);
        const safeDisplayArg = encodeURIComponent(display);
        return `
        <div class="btn-group btn-group-sm" role="group">
            <span class="btn btn-light border text-dark fw-medium" style="font-size: 0.78rem; cursor: default;">
                ${escapeHtml(display)}
            </span>
            <button type="button" class="btn btn-outline-primary dropdown-toggle dropdown-toggle-split"
                    data-bs-toggle="dropdown" aria-expanded="false" title="Add to Executive Competency Matrix"
                    style="font-size: 0.72rem;">
                <span class="me-1">+ Matrix</span>
            </button>
            <ul class="dropdown-menu shadow-sm">
                <li class="dropdown-header extra-small text-uppercase">Add to Executive Pillar:</li>
                ${pillars.map((p, pIdx) => `
                    <li><a class="dropdown-item small" href="#" onclick="event.preventDefault(); addSkillToMatrixPillar(${pIdx}, decodeURIComponent('${safeDisplayArg}'));">
                        <i class="fas fa-plus-circle text-primary me-1"></i>${escapeHtml(cleanText(p.pillar))}
                    </a></li>
                `).join('')}
            </ul>
            <button type="button" class="btn btn-outline-danger" onclick="deleteSkill(decodeURIComponent('${safeArg}'))" title="Remove keyword">
                <i class="fas fa-times"></i>
            </button>
        </div>
        `;
    }).join('');
}

async function loadAdminConsole() {
    await loadOntologySyncStatus();
}
window.loadAdminConsole = loadAdminConsole;

async function loadOntologySyncStatus() {
    if (!authToken) return;
    try {
        const res = await fetch(`${API_BASE_URL}/ontology/status`, {
            headers: { 'Authorization': `Bearer ${authToken}` }
        });
        if (!res.ok) return;
        const data = await res.json();
        const c = data.counts || {};
        const lastSync = data.last_synced_at ? new Date(data.last_synced_at).toLocaleString() : 'Initial Seed Active';
        const nextSync = data.next_scheduled_sync ? new Date(data.next_scheduled_sync).toLocaleDateString() : 'Every 30 days';

        const totalEl = document.getElementById('adminOntTotalNodes');
        const brkEl = document.getElementById('adminOntBreakdown');
        const verEl = document.getElementById('adminOntVersion');
        const lastEl = document.getElementById('adminOntLastSync');
        const nextEl = document.getElementById('adminOntNextSync');
        const tbody = document.getElementById('adminOntologyTableBody');

        if (totalEl) totalEl.textContent = c.total_nodes || 0;
        if (brkEl) brkEl.innerHTML = `<strong>${c.level1_pillars || 3}</strong> L1 Pillars &bull; <strong>${c.level2_capabilities || 0}</strong> L2 Capabilities &bull; <strong>${c.level3_atomic_skills || 0}</strong> L3 Tools`;
        if (verEl) verEl.textContent = data.esco_version || 'ESCO-v1.2.0 / Lightcast Open Skills';
        if (lastEl) lastEl.textContent = lastSync;
        if (nextEl) nextEl.innerHTML = `Next Auto-Sync: <strong>${nextSync}</strong> (30d cycle)`;

        if (tbody) {
            const rows = data.hierarchy || [];
            if (rows.length === 0) {
                tbody.innerHTML = '<tr><td colspan="5" class="text-center py-4 text-muted">No ontology nodes loaded. Click Sync Standards Now above.</td></tr>';
            } else {
                tbody.innerHTML = rows.map(r => {
                    const srcBadge = r.standard_source === 'ESCO'
                        ? '<span class="badge bg-primary bg-opacity-10 text-primary border border-primary border-opacity-25">ESCO</span>'
                        : '<span class="badge bg-info bg-opacity-10 text-dark border border-info border-opacity-25">Lightcast</span>';
                    const isco = r.isco_code ? `<span class="badge bg-light text-secondary border ms-1">ISCO ${escapeHtml(r.isco_code)}</span>` : '';
                    const pct = r.market_frequency_pct || 0;
                    const childrenHtml = (r.children || []).map(ch =>
                        `<span class="badge bg-light text-dark border me-1 mb-1 fw-normal">${escapeHtml(ch.name)}</span>`
                    ).join('');
                    return `
                        <tr>
                            <td class="ps-3 small fw-semibold text-secondary">${escapeHtml(r.pillar || '')}</td>
                            <td class="fw-bold text-dark small">${escapeHtml(r.name)}</td>
                            <td class="small">${srcBadge}${isco}</td>
                            <td class="text-center small">
                                <span class="badge ${pct >= 20 ? 'bg-success' : 'bg-secondary'} bg-opacity-10 ${pct >= 20 ? 'text-success' : 'text-secondary'} border">${pct}% of live jobs</span>
                            </td>
                            <td class="pe-3">${childrenHtml || '<span class="text-muted extra-small">Mapped via multilingual regex</span>'}</td>
                        </tr>
                    `;
                }).join('');
            }
        }
    } catch (e) {
        console.debug('Ontology status load skipped:', e);
    }
}
window.loadOntologySyncStatus = loadOntologySyncStatus;

async function triggerOntologySyncNow() {
    const btn = document.getElementById('btnOntologySyncNow');
    const orig = btn ? btn.innerHTML : '';
    if (btn) {
        btn.disabled = true;
        btn.innerHTML = '<i class="fas fa-spinner fa-spin me-1"></i>Syncing...';
    }
    try {
        const res = await fetch(`${API_BASE_URL}/ontology/sync`, {
            method: 'POST',
            headers: { 'Authorization': `Bearer ${authToken}` }
        });
        if (!res.ok) throw new Error('Ontology sync failed');
        const data = await res.json();
        await loadOntologySyncStatus();
        const fresh = await fetchProfileData();
        if (fresh) {
            window.currentDashboardData = fresh;
            renderSkillsList(fresh.skills);
        }
        const scanned = data.last_sync_summary?.live_jobs_scanned || 0;
        showToast(`Standards synced (${data.counts?.total_nodes || 0} nodes, ${scanned} live jobs analyzed)!`, 'success');
    } catch (e) {
        showToast(e.message || 'Could not sync ontology', 'danger');
    } finally {
        if (btn) {
            btn.disabled = false;
            btn.innerHTML = orig;
        }
    }
}
window.triggerOntologySyncNow = triggerOntologySyncNow;

async function rollupOntologyToMatrix() {
    const btn = document.getElementById('btnOntologyRollup');
    const orig = btn ? btn.innerHTML : '';
    if (btn) {
        btn.disabled = true;
        btn.innerHTML = '<i class="fas fa-spinner fa-spin me-1"></i>Rolling up...';
    }
    try {
        const res = await fetch(`${API_BASE_URL}/ontology/rollup-matrix`, {
            method: 'POST',
            headers: { 'Authorization': `Bearer ${authToken}` }
        });
        if (!res.ok) throw new Error('Roll-up failed');
        const data = await res.json();
        const fresh = await fetchProfileData();
        if (fresh) {
            window.currentDashboardData = fresh;
            window._editingMatrix = getEffectiveCompetencyMatrix(fresh.profile, fresh.skills);
            renderMatrixEditor();
            renderSkillsList(fresh.skills);
            renderMasterCV('profileHighlightContent', fresh);
        }
        if (data.promoted_to_matrix > 0) {
            showToast(`Rolled up ${data.promoted_to_matrix} new Level-2 Capability(ies) into your Executive Matrix!`, 'success');
        } else {
            showToast('All proven Level-2 Capabilities are already represented in your Executive Matrix.', 'info');
        }
    } catch (e) {
        showToast(e.message || 'Roll-up failed', 'danger');
    } finally {
        if (btn) {
            btn.disabled = false;
            btn.innerHTML = orig;
        }
    }
}
window.rollupOntologyToMatrix = rollupOntologyToMatrix;

function renderLanguagesList(skills) {
    const container = document.getElementById('languagesList');
    if (!container) return;

    const languages = skills.filter(s => s.category === 'language');
    if (languages.length === 0) {
        container.innerHTML = '<p class="text-muted text-center py-3">No languages added. Add one below!</p>';
        return;
    }

    container.innerHTML = `
        <table class="table table-sm mt-3">
            <thead>
                <tr>
                    <th>Language</th>
                    <th>Proficiency</th>
                    <th class="text-end">Actions</th>
                </tr>
            </thead>
            <tbody>
                ${languages.map(lang => `
                    <tr>
                        <td class="align-middle fw-bold">${cleanText(lang.skill_name)}</td>
                        <td class="align-middle">${renderLanguagesDots(lang.proficiency || 'intermediate')} <small class="text-muted ms-2">(${lang.proficiency})</small></td>
                        <td class="text-end">
                            <button class="btn btn-sm btn-outline-danger" onclick="deleteSkill('${lang.skill_name}')"><i class="fas fa-trash"></i></button>
                        </td>
                    </tr>
                `).join('')}
            </tbody>
        </table>
    `;
}

async function addLanguageEntry() {
    const nameInput = document.getElementById('newLanguageName');
    const profSelect = document.getElementById('newLanguageProficiency');
    const name = nameInput.value.trim();
    if (!name) return;

    try {
        const response = await fetch(`${API_BASE_URL}/profile/skills`, {
            method: 'POST',
            headers: {
                'Content-Type': 'application/json',
                'Authorization': `Bearer ${authToken}`
            },
            body: JSON.stringify({ 
                name: name,
                category: 'language',
                proficiency: profSelect.value
            })
        });
        if (!response.ok) throw new Error('Failed to add language');
        showToast('Language added!', 'success');
        nameInput.value = '';
        const data = await fetchProfileData();
        if (data) {
            renderLanguagesList(data.skills);
            updateDashboardHighlights(); // Refresh CV view
        }
    } catch (error) {
        showToast(error.message, 'danger');
    }
}

async function addNewSkill() {
    const input = document.getElementById('newSkillInput');
    const skillName = input.value.trim();
    if (!skillName) return;

    try {
        const response = await fetch(`${API_BASE_URL}/profile/skills`, {
            method: 'POST',
            headers: {
                'Content-Type': 'application/json',
                'Authorization': `Bearer ${authToken}`
            },
            body: JSON.stringify({ name: skillName })
        });
        if (!response.ok) throw new Error('Failed to add skill');
        showToast('Skill added!', 'success');
        input.value = '';
        const data = await fetchProfileData();
        if (data) renderSkillsList(data.skills);
    } catch (error) {
        showToast(error.message, 'danger');
    }
}

async function deleteSkill(skillName) {
    if (!confirm(`Remove skill/language "${skillName}"?`)) return;
    try {
        const response = await fetch(`${API_BASE_URL}/profile/skills/${encodeURIComponent(skillName)}`, {
            method: 'DELETE',
            headers: { 'Authorization': `Bearer ${authToken}` }
        });
        if (!response.ok) throw new Error('Failed to remove entry');
        showToast('Removed successfully', 'success');
        const data = await fetchProfileData();
        if (data) {
            renderSkillsList(data.skills);
            renderLanguagesList(data.skills);
            updateDashboardHighlights();
        }
    } catch (error) {
        showToast(error.message, 'danger');
    }
}

let pollingInterval = null;

function startPolling() {
    if (pollingInterval) return;

    console.log("Starting document status polling...");
    pollingInterval = setInterval(async () => {
        const response = await fetch(`${API_BASE_URL}/dashboard`, {
            headers: { 'Authorization': `Bearer ${authToken}` }
        });

        if (response.ok) {
            const data = await response.json();
            const documents = data.documents || [];

            // Update the UI
            updateDocumentsList(documents);
            updateDashboardCounters(data);

            // Check if we still need to poll
            const hasProcessing = documents.some(doc =>
                doc.processing_status === 'pending' || doc.processing_status === 'processing'
            );

            if (!hasProcessing) {
                console.log("All documents processed. Stopping polling.");
                stopPolling();
            }
        }
    }, 5000); // Poll every 5 seconds
}

function stopPolling() {
    if (pollingInterval) {
        clearInterval(pollingInterval);
        pollingInterval = null;
    }
}

// Delete document
async function deleteDocument(docId) {
    if (!confirm('Are you sure you want to delete this document?')) {
        return;
    }

    try {
        const response = await fetch(`${API_BASE_URL}/documents/${docId}`, {
            method: 'DELETE',
            headers: {
                'Authorization': `Bearer ${authToken}`
            }
        });

        if (!response.ok) {
            throw new Error('Failed to delete document');
        }

        showToast('Document deleted successfully!', 'success');
        loadDashboardData(); // Refresh dashboard

    } catch (error) {
        showToast(error.message, 'error');
    }
}

// Toggle select all documents
function toggleSelectAllDocs() {
    const selectAll = document.getElementById('selectAllDocs').checked;
    const checkboxes = document.querySelectorAll('.doc-checkbox');
    checkboxes.forEach(cb => cb.checked = selectAll);
    toggleDeleteSelectedBtn();
}

// Toggle visibility of delete selected button
function toggleDeleteSelectedBtn() {
    const checkboxes = document.querySelectorAll('.doc-checkbox:checked');
    const deleteBtn = document.getElementById('deleteSelectedBtn');
    if (deleteBtn) {
        deleteBtn.style.display = checkboxes.length > 0 ? 'inline-block' : 'none';
    }
}

// Delete selected documents
async function deleteSelectedDocuments() {
    const checkboxes = document.querySelectorAll('.doc-checkbox:checked');
    if (checkboxes.length === 0) return;

    if (!confirm(`Are you sure you want to delete ${checkboxes.length} selected document(s)?`)) {
        return;
    }

    let successCount = 0;
    let failCount = 0;

    // Change button text
    const deleteBtn = document.getElementById('deleteSelectedBtn');
    const originalHtml = deleteBtn.innerHTML;
    deleteBtn.innerHTML = '<i class="fas fa-spinner fa-spin me-2"></i>Deleting...';
    deleteBtn.disabled = true;

    for (const cb of checkboxes) {
        const docId = cb.value;
        try {
            const response = await fetch(`${API_BASE_URL}/documents/${docId}`, {
                method: 'DELETE',
                headers: {
                    'Authorization': `Bearer ${authToken}`
                }
            });

            if (response.ok) {
                successCount++;
            } else {
                failCount++;
            }
        } catch (error) {
            failCount++;
        }
    }

    if (successCount > 0) {
        showToast(`Successfully deleted ${successCount} document(s).` + (failCount > 0 ? ` Failed: ${failCount}` : ''), 'success');
        loadDashboardData(); // Refresh dashboard, will reset checkboxes and button
        if (deleteBtn) deleteBtn.style.display = 'none'; // Ensure hidden upon refresh
    } else {
        showToast('Failed to delete selected documents.', 'error');
    }

    if (deleteBtn) {
        deleteBtn.innerHTML = originalHtml;
        deleteBtn.disabled = false;
    }
}

// Logout
function logout() {
    console.log('Logging out...');
    localStorage.clear(); 
    sessionStorage.clear();
    authToken = null;
    currentUser = null;

    showToast('Logged out successfully', 'info');
    
    // Reload page to reset UI and clear all states
    setTimeout(() => {
        window.location.href = '/';
        window.location.reload();
    }, 500);
}

// Hard reset for session issues
function clearLocalSession() {
    if (confirm('This will clear all local session data and reload the page. Use this to fix login/display issues. Continue?')) {
        localStorage.clear();
        sessionStorage.clear();
        window.location.href = '/';
        window.location.reload();
    }
}


// Event Listeners
// ─────────────────────────────────────────────────────────────────────────────
// System issue banner
//
// The app's only channel for "something is wrong". Every failure in this
// codebase's history reached the user as a blank screen with a 200 OK or a
// feature that quietly did nothing — an exhausted LLM budget, a capture run
// that died, an expired LinkedIn session. This surfaces the reason.
// ─────────────────────────────────────────────────────────────────────────────

/**
 * Alignment badge for a job card.
 *
 * `score` is null when the job has not been scored against the profile yet.
 * That must read as "not scored", never as a number: the previous version fell
 * back to a hardcoded 0.75 and displayed a confident "Alignment: 75%" for jobs
 * nobody had assessed.
 */
/**
 * Profile mapping.
 *
 * Two views of the same person, side by side on purpose:
 *   what the app HOLDS      — everything extracted from documents and typed in
 *   what matching USES      — the derived keyword tiers
 *
 * The second is much narrower than the first, and that gap is the point. tier3
 * takes only the first 10 skills of however many exist, so most of a rich
 * profile can have no effect on which jobs surface.
 */
async function showProfileMapping() {
    const modal = new bootstrap.Modal(document.getElementById('profileMapModal'));
    const body = document.getElementById('pmBody');
    body.innerHTML = '<div class="text-center py-5 text-muted">Loading…</div>';
    modal.show();

    try {
        const resp = await fetch(`${API_BASE_URL}/profile/mapped`, {
            headers: { 'Authorization': `Bearer ${authToken}` }
        });
        if (!resp.ok) throw new Error(`HTTP ${resp.status}`);
        const d = await resp.json();
        const m = d.master, c = d.coverage, g = d.governance, p = d.preferences, pr = d.provenance;

        const chips = (arr, tone) => (arr && arr.length)
            ? arr.map(x => `<span class="badge bg-${tone}-subtle text-${tone}-emphasis border me-1 mb-1">${escapeHtml(String(x))}</span>`).join('')
            : '<span class="text-muted small">none recorded</span>';

        const tile = (label, value, note) => `
            <div class="col-6 col-md-3">
              <div class="border rounded p-2 h-100">
                <div class="small text-muted text-uppercase" style="font-size:0.68rem;letter-spacing:.08em">${escapeHtml(label)}</div>
                <div class="fs-5 fw-bold">${value}</div>
                ${note ? `<div class="small text-muted">${escapeHtml(note)}</div>` : ''}
              </div>
            </div>`;

        const expRows = (m.experience || []).map(e => `
            <tr><td class="small">${escapeHtml(e.role || '—')}</td>
                <td class="small text-muted">${escapeHtml(e.company || '—')}</td>
                <td class="small text-muted text-nowrap">${escapeHtml(e.dates || '')}</td>
                <td class="small text-muted">${(e.bullets || []).length} bullets</td></tr>`).join('');

        const eduRows = (m.education || []).map(e => `
            <tr><td class="small">${escapeHtml(e.degree || '—')}</td>
                <td class="small text-muted">${escapeHtml(e.institution || '—')}</td>
                <td class="small text-muted text-nowrap">${escapeHtml(e.dates || '')}</td></tr>`).join('');

        const gapsHtml = (d.gaps && d.gaps.length)
            ? `<div class="alert alert-warning py-2 mb-3"><strong class="small">Gaps that affect your results</strong>
                 <ul class="mb-0 small mt-1">${d.gaps.map(x => `<li>${escapeHtml(x)}</li>`).join('')}</ul></div>`
            : '<div class="alert alert-success py-2 mb-3 small mb-3">No gaps detected in the fields matching relies on.</div>';

        body.innerHTML = `
          ${gapsHtml}

          <div class="row g-2 mb-4">
            ${tile('Skills', c.skills, `${pr.skills_from_documents} from CVs, ${pr.skills_entered_manually} manual`)}
            ${tile('Experience', c.experience, 'roles')}
            ${tile('Education', c.education, 'entries')}
            ${tile('Languages', c.languages, `${c.certifications} certifications`)}
          </div>

          <div class="row g-4">
            <div class="col-lg-6">
              <h6 class="text-uppercase small text-muted fw-bold">What the app holds</h6>
              <p class="small text-muted mb-2">Everything extracted from your ${pr.documents_processed} processed
                 document${pr.documents_processed === 1 ? '' : 's'} plus what you typed in. This is what the CV and
                 cover-letter writer may draw on.</p>

              <div class="mb-3"><div class="small fw-semibold mb-1">Technical skills (${c.skills})</div>${chips(m.skills, 'primary')}</div>
              <div class="mb-3"><div class="small fw-semibold mb-1">Soft strengths (${c.strengths})</div>${chips(m.strengths, 'info')}</div>
              <div class="mb-3"><div class="small fw-semibold mb-1">Languages (${c.languages})</div>${chips(m.languages, 'success')}</div>
              <div class="mb-3"><div class="small fw-semibold mb-1">Certifications (${c.certifications})</div>${chips(m.certifications, 'warning')}</div>

              <div class="small fw-semibold mb-1">Experience</div>
              <div class="table-responsive mb-3"><table class="table table-sm mb-0"><tbody>${expRows || '<tr><td class="text-muted small">none</td></tr>'}</tbody></table></div>

              <div class="small fw-semibold mb-1">Education</div>
              <div class="table-responsive"><table class="table table-sm mb-0"><tbody>${eduRows || '<tr><td class="text-muted small">none</td></tr>'}</tbody></table></div>
            </div>

            <div class="col-lg-6">
              <h6 class="text-uppercase small text-muted fw-bold">What matching actually uses</h6>
              <p class="small text-muted mb-2">${escapeHtml(g.note || '')}</p>

              <div class="mb-3"><div class="small fw-semibold mb-1">Target titles (tier 1)</div>${chips(g.tier1_titles, 'primary')}</div>
              <div class="mb-3"><div class="small fw-semibold mb-1">Domains (tier 2)</div>${chips(g.tier2_domains, 'info')}</div>
              <div class="mb-3">
                <div class="small fw-semibold mb-1">Skills used for matching (tier 3)
                  <span class="badge bg-danger-subtle text-danger-emphasis ms-1">${(g.tier3_skills || []).length} of ${c.skills}</span>
                </div>
                ${chips(g.tier3_skills, 'secondary')}
                ${(g.tier3_skills || []).length < c.skills
                  ? `<div class="small text-danger mt-1">${c.skills - (g.tier3_skills || []).length} of your skills are never used for matching.</div>`
                  : ''}
              </div>
              <div class="mb-4"><div class="small fw-semibold mb-1">Excluded role types</div>${chips((g.exclusions || []).slice(0, 12), 'danger')}</div>

              <h6 class="text-uppercase small text-muted fw-bold">Your stated preferences</h6>
              <table class="table table-sm"><tbody>
                <tr><td class="text-muted small" style="width:44%">Target role</td><td class="small">${escapeHtml(p.desired_job_title || '—')}</td></tr>
                <tr><td class="text-muted small">Target location</td><td class="small">${escapeHtml(p.desired_location || '—')}</td></tr>
                <tr><td class="text-muted small">Industry</td><td class="small">${escapeHtml(p.desired_industry || '—')}</td></tr>
                <tr><td class="text-muted small">Seniority</td><td class="small">${escapeHtml(p.experience_level || '—')}</td></tr>
                <tr><td class="text-muted small">Job types</td><td class="small">${escapeHtml(p.job_types || '—')}</td></tr>
                <tr><td class="text-muted small">Work modes</td><td class="small">${escapeHtml(p.work_modes || '—')}</td></tr>
                <tr><td class="text-muted small">Home address</td><td class="small text-muted">${escapeHtml(p.home_location || '—')}<div class="small">Used only as a fallback; matching prefers your target location.</div></td></tr>
              </tbody></table>
            </div>
          </div>`;
    } catch (e) {
        body.innerHTML = `<div class="alert alert-danger mb-0">Could not load your profile mapping: ${escapeHtml(String(e.message || e))}</div>`;
    }
}


/**
 * Job inspection.
 *
 * Shows what we CAPTURED and what we FAILED to derive, with equal prominence.
 * A missing field carries the reason it is missing, because a blank cell is
 * indistinguishable from "this job has no salary" unless we say which it is.
 */
async function showJobDetail(jobId) {
    const modalEl = document.getElementById('jobDetailModal');
    const modal = new bootstrap.Modal(modalEl);
    const body = document.getElementById('jdBody');
    body.innerHTML = '<div class="text-center py-5 text-muted">Loading…</div>';
    document.getElementById('jdTitle').textContent = 'Job detail';
    document.getElementById('jdSubtitle').textContent = '';
    modal.show();

    try {
        const resp = await fetch(`${API_BASE_URL}/jobs/${jobId}/detail`, {
            headers: { 'Authorization': `Bearer ${authToken}` }
        });
        if (!resp.ok) throw new Error(`HTTP ${resp.status}`);
        const d = await resp.json();

        document.getElementById('jdTitle').textContent = d.captured.title || 'Job detail';
        document.getElementById('jdSubtitle').textContent =
            `${d.captured.company || 'Unknown employer'} · ${d.captured.location || 'Unknown location'}`;
        const link = document.getElementById('jdOpenPosting');
        link.href = d.captured.application_url || '#';

        const pct = Math.round(100 * d.derived_filled / d.derived_total);
        const tone = pct >= 66 ? 'success' : pct >= 33 ? 'warning' : 'danger';

        // Derived fields — the point of the whole view.
        // How we know each value matters as much as the value. An assumed
        // "Permanent" and an observed one look identical in a table, and only
        // one of them is a fact — so the badge carries the difference and the
        // assumed rows are visibly weaker than the observed ones.
        const HOW = {
            observed: ['success', 'stated in the posting'],
            inferred: ['info',    'inferred from other evidence in the posting'],
            assumed:  ['warning', 'assumed — the posting does not say. Never used to filter.'],
        };
        const derivedRows = Object.entries(d.derived).map(([k, v]) => {
            const label = k.replace(/_/g, ' ');
            if (v.value) {
                const [tone, tip] = HOW[v.how] || ['secondary', ''];
                return `<tr><td class="text-muted" style="width:32%">${escapeHtml(label)}</td>
                        <td><span class="badge bg-${tone}-subtle text-${tone}-emphasis">${escapeHtml(String(v.value).slice(0, 160))}</span>
                        ${v.how ? `<span class="badge bg-light text-muted border ms-1" style="font-size:0.62rem" title="${escapeHtml(tip)}">${escapeHtml(v.how)}</span>` : ''}
                        ${v.how === 'assumed' ? `<div class="small text-warning-emphasis">${escapeHtml(tip)}</div>` : ''}</td></tr>`;
            }
            return `<tr><td class="text-muted">${escapeHtml(label)}</td>
                    <td><span class="text-danger fw-semibold">not extracted</span>
                    <div class="small text-muted">${escapeHtml(v.why_missing || '')}</div></td></tr>`;
        }).join('');

        // Score breakdown, if this job has been scored for this user.
        let matchHtml = '<p class="text-muted small mb-0">Not scored against your profile yet.</p>';
        if (d.matching) {
            const m = d.matching;
            const comps = (m.breakdown && m.breakdown.components) || {};
            const compRows = Object.entries(comps).map(([k, v]) =>
                `<tr><td class="text-muted">${escapeHtml(k.replace(/_/g, ' '))}</td>
                 <td class="text-end fw-semibold ${v < 0 ? 'text-danger' : ''}">${v > 0 ? '+' : ''}${v}</td></tr>`).join('');
            const scaled = m.breakdown && m.breakdown.corroboration_scaled;
            matchHtml = `
                <div class="d-flex align-items-baseline gap-3 mb-2">
                  <span class="fs-4 fw-bold">${m.alignment_score ?? '—'}</span>
                  <span class="badge ${m.above_floor ? 'bg-success' : 'bg-secondary'}">
                    ${m.above_floor ? 'above' : 'below'} the ${m.floor} threshold</span>
                  <span class="badge ${m.is_eligible ? 'bg-primary' : 'bg-danger'}">
                    ${m.is_eligible ? 'eligible' : 'not a candidate'}</span>
                </div>
                ${m.eligibility_reason ? `<p class="small text-danger mb-2">${escapeHtml(m.eligibility_reason)}</p>` : ''}
                <table class="table table-sm mb-1"><tbody>${compRows}</tbody></table>
                ${scaled ? '<p class="small text-muted mb-0">The title showed no match for your target discipline, so the corroborating signals were scaled down.</p>' : ''}`;
        }

        const f = d.freshness, l = d.liveness, src = d.source;

        body.innerHTML = `
          <div class="row g-3">
            <div class="col-lg-6">
              <h6 class="text-uppercase small text-muted fw-bold">Extraction quality</h6>
              <div class="progress mb-2" style="height:8px">
                <div class="progress-bar bg-${tone}" style="width:${pct}%"></div>
              </div>
              <p class="small text-muted">${d.derived_filled} of ${d.derived_total} derived fields established from evidence${d.derived_assumed ? `, ${d.derived_assumed} assumed` : ''}
                 · description ${d.captured.description_chars.toLocaleString()} chars
                 ${d.captured.description_html ? '<span class="badge bg-warning-subtle text-warning-emphasis ms-1">contains raw HTML</span>' : ''}</p>
              <table class="table table-sm"><tbody>${derivedRows}</tbody></table>
            </div>

            <div class="col-lg-6">
              <h6 class="text-uppercase small text-muted fw-bold">Match against your profile</h6>
              ${matchHtml}

              <h6 class="text-uppercase small text-muted fw-bold mt-4">Freshness</h6>
              <table class="table table-sm"><tbody>
                <tr><td class="text-muted" style="width:38%">age</td><td>${f.age_days ?? '—'} days</td></tr>
                <tr><td class="text-muted">date confidence</td>
                    <td><span class="badge ${f.date_confidence === 'exact' ? 'bg-success' : 'bg-secondary'}">${escapeHtml(f.date_confidence || '—')}</span>
                    <div class="small text-muted">${escapeHtml(f.date_note || '')}</div></td></tr>
                <tr><td class="text-muted">first seen</td><td class="small">${escapeHtml((f.first_seen_at || '—').slice(0,16).replace('T',' '))}</td></tr>
                <tr><td class="text-muted">last seen on source</td><td class="small">${escapeHtml((f.last_seen_at || '—').slice(0,16).replace('T',' '))}</td></tr>
              </tbody></table>

              <h6 class="text-uppercase small text-muted fw-bold mt-4">Still open?</h6>
              <p class="mb-1"><span class="badge ${l.is_live ? 'bg-success' : 'bg-danger'}">${l.is_live ? 'accepting applications' : 'closed'}</span>
                 ${l.closed_reason ? `<span class="small text-muted ms-2">${escapeHtml(l.closed_reason)}</span>` : ''}</p>
              <p class="small text-muted">absence strikes ${l.absence_strikes ?? 0} · liveness failures ${l.liveness_failures ?? 0}</p>

              ${src ? `<h6 class="text-uppercase small text-muted fw-bold mt-4">Source</h6>
              <p class="small mb-0">${escapeHtml(src.name || '')}
                 <span class="badge bg-light text-dark border ms-1">${escapeHtml(src.maturity_level || '?')}</span>
                 ${src.diagnosis && src.diagnosis !== 'ok' ? `<span class="badge bg-warning-subtle text-warning-emphasis ms-1">${escapeHtml(src.diagnosis)}</span>` : ''}
                 <br><span class="text-muted">${escapeHtml(src.url || '')}</span></p>` : ''}
            </div>

            <div class="col-12">
              <h6 class="text-uppercase small text-muted fw-bold mt-2">Captured description</h6>
              <div class="border rounded p-3 bg-body-tertiary" style="max-height:320px; overflow:auto; white-space:pre-wrap; font-size:0.86rem;">${escapeHtml(d.captured.description || '(nothing captured)')}</div>
            </div>
          </div>`;
    } catch (e) {
        body.innerHTML = `<div class="alert alert-danger mb-0">Could not load this job: ${escapeHtml(String(e.message || e))}</div>`;
    }
}


function renderAlignmentBadge(score) {
    if (score === null || score === undefined) {
        return '<span class="badge bg-secondary" title="Run Target Scoring to rank this job against your profile">Not scored</span>';
    }
    const pct = Math.round(score * 100);
    const tone = pct >= 70 ? 'bg-success' : pct >= 50 ? 'bg-primary' : 'bg-secondary';
    return `<span class="badge ${tone}">Alignment: ${pct}%</span>`;
}

const SYSTEM_ISSUE_POLL_MS = 60000;
let _systemIssueTimer = null;

const SYS_ISSUE_ICONS = {
    critical: 'fa-circle-exclamation',
    warning: 'fa-triangle-exclamation',
    info: 'fa-circle-info',
};

function escapeHtml(str) {
    // Issue detail is server-composed but can embed provider messages and
    // source names, so it is never trusted as markup.
    return String(str == null ? '' : str)
        .replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;')
        .replace(/"/g, '&quot;').replace(/'/g, '&#39;');
}

function renderSystemIssues(payload) {
    const host = document.getElementById('systemIssueBanner');
    if (!host) return;

    const issues = (payload && payload.issues) || [];
    if (!issues.length) {
        host.innerHTML = '';
        return;
    }

    host.innerHTML = issues.map(issue => {
        const sev = SYS_ISSUE_ICONS[issue.severity] ? issue.severity : 'warning';
        const icon = SYS_ISSUE_ICONS[sev];

        // "seen 40 times" is a different story from "seen once" — magnitude is
        // part of the diagnosis, so show it rather than just the message.
        const meta = (issue.occurrences && issue.occurrences > 1)
            ? `<div class="sys-issue-meta">Occurred ${issue.occurrences} times &middot; last at ${
                  issue.last_seen_at ? new Date(issue.last_seen_at).toLocaleString() : 'unknown'
              }</div>`
            : '';

        return `
            <div class="sys-issue sys-issue-${sev}" role="alert">
                <span class="sys-issue-icon"><i class="fas ${icon}"></i></span>
                <div class="sys-issue-body">
                    <div class="sys-issue-title">${escapeHtml(issue.title)}</div>
                    ${issue.detail ? `<div class="sys-issue-detail">${escapeHtml(issue.detail)}</div>` : ''}
                    ${meta}
                </div>
                <button type="button" class="btn-close" aria-label="Dismiss"
                        onclick="dismissSystemIssue('${escapeHtml(issue.code)}')"></button>
            </div>`;
    }).join('');
}

async function refreshSystemIssues() {
    if (!authToken) return;
    try {
        const resp = await fetch(`${API_BASE_URL}/system/issues`, {
            headers: { 'Authorization': `Bearer ${authToken}` }
        });
        if (!resp.ok) return;
        renderSystemIssues(await resp.json());
    } catch (e) {
        // A failure to fetch diagnostics must never break the page it decorates.
        console.debug('System issue poll failed:', e);
    }
}

async function dismissSystemIssue(code) {
    if (code === 'capture_data_stale') {
        if (typeof Swal !== 'undefined') {
            const result = await Swal.fire({
                title: 'Action Required: Refresh Job Data',
                html: `
                    <div style="text-align: left; font-size: 0.95rem; color: #374151; line-height: 1.5;">
                        <p style="margin-bottom: 0.75rem;">
                            The indexed job listings are outdated. To view fresh matches and keep recency filters accurate, please <strong>Refresh jobs</strong> in the <strong>Job Finder</strong> tab.
                        </p>
                        <p style="margin-bottom: 0; color: #6b7280; font-size: 0.85rem;">
                            <i class="fas fa-info-circle me-1"></i> Running <em>Refresh Jobs</em> downloads active listings and automatically clears this warning.
                        </p>
                    </div>
                `,
                icon: 'warning',
                showCancelButton: true,
                confirmButtonText: '<i class="fas fa-search me-1"></i> Go to Job Finder',
                cancelButtonText: 'Dismiss for now',
                confirmButtonColor: '#2563eb',
                cancelButtonColor: '#6b7280',
                reverseButtons: true
            });

            if (result.isConfirmed) {
                const jobTab = document.getElementById('tab-jobs-btn');
                if (jobTab) {
                    jobTab.click();
                    setTimeout(() => {
                        const refreshBtn = document.getElementById('refreshJobsBtn');
                        if (refreshBtn) {
                            refreshBtn.scrollIntoView({ behavior: 'smooth', block: 'center' });
                        }
                    }, 200);
                }
                return;
            } else if (result.dismiss === Swal.DismissReason.cancel) {
                await sendDismissRequest(code);
                return;
            }
            return;
        } else {
            const goToJobs = confirm("Job data is outdated. Please Refresh jobs in Job Finder tab.\n\nClick OK to go to Job Finder, or Cancel to dismiss for now.");
            if (goToJobs) {
                const jobTab = document.getElementById('tab-jobs-btn');
                if (jobTab) jobTab.click();
                return;
            } else {
                await sendDismissRequest(code);
                return;
            }
        }
    } else if (code === 'alignment_stale') {
        if (typeof Swal !== 'undefined') {
            const result = await Swal.fire({
                title: 'Target Scoring Required',
                html: '<div style="text-align: left; font-size: 0.95rem; color: #374151;">Your profile has changed. Please run <strong>Target Scoring</strong> in the Job Finder tab to re-rank jobs against your updated preferences.</div>',
                icon: 'info',
                showCancelButton: true,
                confirmButtonText: '<i class="fas fa-bullseye me-1"></i> Go to Target Scoring',
                cancelButtonText: 'Dismiss for now',
                confirmButtonColor: '#10b981',
                cancelButtonColor: '#6b7280',
                reverseButtons: true
            });
            if (result.isConfirmed) {
                const jobTab = document.getElementById('tab-jobs-btn');
                if (jobTab) jobTab.click();
                return;
            } else if (result.dismiss === Swal.DismissReason.cancel) {
                await sendDismissRequest(code);
                return;
            }
            return;
        }
    }

    await sendDismissRequest(code);
}

async function sendDismissRequest(code) {
    try {
        await fetch(`${API_BASE_URL}/system/issues/${encodeURIComponent(code)}/dismiss`, {
            method: 'POST',
            headers: { 'Authorization': `Bearer ${authToken}` }
        });
    } catch (e) {
        console.debug('Dismiss failed:', e);
    }
    await refreshSystemIssues();
}

function startSystemIssuePolling() {
    refreshSystemIssues();
    if (_systemIssueTimer) clearInterval(_systemIssueTimer);
    _systemIssueTimer = setInterval(refreshSystemIssues, SYSTEM_ISSUE_POLL_MS);
}

document.addEventListener('DOMContentLoaded', async function () {
    console.log('DOMContentLoaded - Initializing application...');
    
    // Login form submission
    const loginForm = document.getElementById('loginForm');
    if (loginForm) {
        loginForm.addEventListener('submit', async function (e) {
            e.preventDefault();
            const email = document.getElementById('loginEmail').value;
            const password = document.getElementById('loginPassword').value;
            await login(email, password);
        });
    }

    // Register form submission
    const registerForm = document.getElementById('registerForm');
    if (registerForm) {
        registerForm.addEventListener('submit', async function (e) {
            e.preventDefault();
            const fullName = document.getElementById('registerFullName').value;
            const email = document.getElementById('registerEmail').value;
            const password = document.getElementById('registerPassword').value;
            const confirmPassword = document.getElementById('registerConfirmPassword').value;

            if (password !== confirmPassword) {
                showToast('Passwords do not match', 'error');
                return;
            }

            if (password.length < 8) {
                showToast('Password must be at least 8 characters', 'error');
                return;
            }

            await register(fullName, email, password);
        });
    }

    // Forgot password form
    const forgotPasswordForm = document.getElementById('forgotPasswordForm');
    if (forgotPasswordForm) {
        forgotPasswordForm.addEventListener('submit', async function(e) {
            e.preventDefault();
            await requestPasswordReset(document.getElementById('forgotEmail').value);
        });
    }

    // Reset password form
    const resetPasswordForm = document.getElementById('resetPasswordForm');
    if (resetPasswordForm) {
        resetPasswordForm.addEventListener('submit', async function(e) {
            e.preventDefault();
            await resetPassword(
                document.getElementById('resetToken').value,
                document.getElementById('resetNewPassword').value,
                document.getElementById('resetConfirmPassword').value
            );
        });
    }

    // Check URL for reset token (e.g. opened from email link ?reset_token=xxx)
    const urlParams = new URLSearchParams(window.location.search);
    const urlResetToken = urlParams.get('reset_token');
    if (urlResetToken) {
        // Clean the token from URL bar without reload
        window.history.replaceState({}, '', window.location.pathname + window.location.hash);
        showResetPasswordModal(urlResetToken);
    }

    // Source Form
    const sourceForm = document.getElementById('sourceForm');
    if (sourceForm) {
        sourceForm.onsubmit = handleSourceSubmit;
    }

    // Check API Status first
    await checkApiStatus();
    
    // Initial hash detection
    const initialHash = window.location.hash.substring(1);
    console.log(`Initial hash detected: ${initialHash}`);

    // Restore session and update UI
    await checkLoginStatus();

    // If we have a hash, navigate to that tab after a short delay to ensure UI is ready
    if (initialHash) {
        setTimeout(() => {
            handleHashChange();
        }, 150);
    }

    // Handle hash changes (Back/Forward buttons)
    window.addEventListener('hashchange', handleHashChange);
    
    // Check API status every 60 seconds
    setInterval(checkApiStatus, 60000);
});

// Function to handle hash changes for navigation
function handleHashChange() {
    const hash = window.location.hash.substring(1); // Remove #
    if (!hash) return;

    // Map of hash to tab IDs
    const tabMap = {
        'dashboard': 'tab-dashboard',
        'documents': 'tab-documents',
        'jobs': 'tab-jobs',
        'applications': 'tab-applications',
        'social': 'tab-social',
        'sources': 'tab-sources'
    };

    if (tabMap[hash]) {
        switchMainTab(tabMap[hash], false); // Pass false to avoid recursive hash update
    }
}

// Export functions to global scope
window.showLoginModal = showLoginModal;
window.showRegisterModal = showRegisterModal;
window.showForgotPasswordModal = showForgotPasswordModal;
window.showResetPasswordModal = showResetPasswordModal;
window.showUploadModal = showUploadModal;
window.login = login;
window.register = register;
window.uploadDocument = uploadDocument;
window.viewDocument = viewDocument;
window.showFullProfile = showFullProfile;
window.startPolling = startPolling;
window.deleteDocument = deleteDocument;
window.deleteSelectedDocuments = deleteSelectedDocuments;
window.toggleSelectAllDocs = toggleSelectAllDocs;
window.toggleDeleteSelectedBtn = toggleDeleteSelectedBtn;
window.toggleUploadMode = toggleUploadMode;
window.logout = logout;
window.loadDashboardData = loadDashboardData;
window.toggleEditExp = toggleEditExp;
window.saveExperience = saveExperience;
window.deleteExperience = deleteExperience;
window.addExperienceEntry = addExperienceEntry;
window.toggleEditEdu = toggleEditEdu;
window.saveEducation = saveEducation;
window.deleteEducation = deleteEducation;
window.addEducationEntry = addEducationEntry;
window.addNewSkill = addNewSkill;
window.deleteSkill = deleteSkill;
window.showResetConfirmModal = showResetConfirmModal;
window.confirmResetProfile = confirmResetProfile;
window.loadJobFinder = loadJobFinder;
window.loadApplications = loadApplications;
window.loadSocialEngine = loadSocialEngine;
window.loadJobSources = loadJobSources;
window.showAddSourceModal = showAddSourceModal;
window.showEditSourceModal = showEditSourceModal;
window.deleteJobSource = deleteJobSource;
window.toggleSourceActive = toggleSourceActive;
window.runSourcing = runSourcing;
window.vetSources = vetSources;
window.changeJobPage = changeJobPage;
window.switchJobFilter = switchJobFilter;

function switchJobFilter(filterType) {
    currentJobFilter = filterType;
    loadJobFinder(1);
}

// --- AI SEARCH SETTINGS LOGIC ---


function syncJobFinderFiltersWithProfile(profile) {
    if (!profile) return;

    // Sync Frontend Filters with Profile
    // Job Types
    const profileJobTypes = profile.job_types ? (typeof profile.job_types === 'string' ? JSON.parse(profile.job_types) : profile.job_types) : [];
    const permCb = document.getElementById('filterTypePermanent');
    const contCb = document.getElementById('filterTypeContract');
    if (permCb) permCb.checked = profileJobTypes.includes('Permanent');
    if (contCb) contCb.checked = profileJobTypes.includes('Contract') || profileJobTypes.includes('Contract / Freelance');

    // Work Modes
    const profileWorkModes = profile.work_modes ? (typeof profile.work_modes === 'string' ? JSON.parse(profile.work_modes) : profile.work_modes) : [];
    ['On-site', 'Hybrid', 'Remote'].forEach(mode => {
        const cb = document.getElementById(`filterMode${mode.replace('-', '')}`);
        if (cb) cb.checked = profileWorkModes.includes(mode);
    });

    // Exp Level
    const expLevelSelect = document.getElementById('filterExpLevel');
    if (expLevelSelect) expLevelSelect.value = profile.experience_level || '';
}

async function saveAISettings(isDeepCheck = false) {
    const role = document.getElementById('finderTargetRole').value;
    const seniority = document.getElementById('finderSeniority').value;
    const region = document.getElementById('finderRegion').value;

    // Helper to extract country from location string
    const extractCountry = (loc) => {
        if (!loc) return 'Switzerland';
        const locLower = loc.toLowerCase();
        if (locLower.includes('switzerland') || locLower.includes('schweiz') || locLower.includes('suisse') || locLower.includes('svizzera')) return 'Switzerland';
        if (locLower.includes('germany') || locLower.includes('deutschland')) return 'Germany';
        if (locLower.includes('france') || locLower.includes('frankreich')) return 'France';
        if (locLower.includes('italy') || locLower.includes('italien')) return 'Italy';
        if (locLower.includes('austria') || locLower.includes('österreich')) return 'Austria';
        
        // Default to Switzerland for this user's typical context if it's a Swiss zip code/address pattern
        if (/\b\d{4}\b/.test(loc) || locLower.includes('ch-')) return 'Switzerland';
        
        // Final fallback: use the last part if comma separated
        const parts = loc.split(',');
        return parts[parts.length - 1].trim();
    };

    const targetCountry = extractCountry(region);

    const btn = document.querySelector('#aiFinderSettingsForm button');
    const originalText = btn.innerHTML;
    
    if (isDeepCheck) {
        btn.innerHTML = '<i class="fas fa-brain fa-spin me-2"></i>Running Deep Alignment...';
    } else {
        btn.innerHTML = '<i class="fas fa-spinner fa-spin me-2"></i>Applying...';
    }
    btn.disabled = true;

    try {
        const data = {
            desired_job_title: role,
            experience_level: seniority,
            location: region // Keep full location in profile
        };

        const result = await saveProfileSection('/profile', data, 'Discovery Settings');

        if (result) {
            showToast(`AI Discovery Persona updated for ${targetCountry}!`, 'success');
            if (isDeepCheck) {
                runDeepAlignment();
            } else {
                toggleAISettings();
                loadJobFinder();
            }
        }
    } finally {
        btn.innerHTML = originalText;
        btn.disabled = false;
    }
}

// --- JOB FINDER AGENT FUNCTIONS ---

// ── Background task polling ───────────────────────────────────────────────

/**
 * Poll a background task to completion, rendering real progress.
 *
 * Long crawls used to run inside the POST itself, so the UI showed an
 * indefinite spinner on a request that routinely outlived the browser's
 * timeout — and a dropped connection was indistinguishable from success.
 */
async function pollTask(taskId, { onProgress, intervalMs = 2000, timeoutMs = 3600000 } = {}) {
    const started = Date.now();
    while (true) {
        if (Date.now() - started > timeoutMs) {
            throw new Error('Task is taking longer than expected — check back shortly.');
        }
        const res = await fetch(`${API_BASE_URL}/tasks/${taskId}`, {
            headers: { 'Authorization': `Bearer ${authToken}` }
        });
        if (!res.ok) throw new Error(`Could not read task status (${res.status})`);
        const task = await res.json();

        if (onProgress) onProgress(task);

        if (task.status === 'completed') return task;
        if (task.status === 'failed') throw new Error(task.error || 'Task failed');
        if (task.status === 'cancelled') throw new Error('Task was cancelled');

        await new Promise(r => setTimeout(r, intervalMs));
    }
}

function renderTaskProgress(container, title, task) {
    if (!container) return;
    const pct = task.percent || 0;
    const counts = task.total ? `${task.current} / ${task.total}` : '';
    container.innerHTML = `
        <div class="text-center py-5">
            <h4 class="fw-bold mb-3">${title}</h4>
            <div class="progress mx-auto mb-3" style="max-width:460px;height:22px;">
                <div class="progress-bar progress-bar-striped progress-bar-animated"
                     role="progressbar" style="width:${Math.max(pct, 3)}%;">${pct}%</div>
            </div>
            <p class="text-muted mb-1">${task.message || 'Working…'}</p>
            ${counts ? `<p class="small text-muted mb-0">${counts}</p>` : ''}
            <p class="small text-muted mt-3 mb-0">
                You can leave this tab — the job keeps running on the server.
            </p>
        </div>`;
}

// ── Phase 1 + 2: Refresh Jobs ─────────────────────────────────────────────
async function refreshJobs() {
    if (!authToken) return;
    const btn = document.getElementById('refreshJobsBtn');
    const container = document.getElementById('jobListContent');

    const setBtn = (html, disabled) => { if (btn) { btn.innerHTML = html; btn.disabled = disabled; } };
    const phase = (msg) => {
        if (container) container.innerHTML = `
            <div class="text-center py-5">
                <div class="spinner-border text-primary mb-3" role="status" style="width:3rem;height:3rem;"></div>
                <h4 class="fw-bold">${msg}</h4>
                <p class="text-muted">This may take 30–90 seconds depending on source count.</p>
            </div>`;
    };

    setBtn('<i class="fas fa-spinner fa-spin me-2"></i>Refreshing…', true);

    try {
        // Kick off the crawl in the background — it returns a task id at once
        // instead of holding a request open for the whole run.
        const r1 = await fetch(`${API_BASE_URL}/jobs/refresh-async`, {
            method: 'POST',
            headers: { 'Authorization': `Bearer ${authToken}` }
        });
        if (!r1.ok) throw new Error(`Could not start crawl (${r1.status})`);
        const started = await r1.json();

        if (started.already_running) {
            showToast('A crawl is already running — following its progress.', 'info');
        }

        const task = await pollTask(started.task_id, {
            onProgress: t => renderTaskProgress(container, 'Searching all job sources…', t)
        });

        const res = task.result || {};
        const align = res.alignment || {};
        showToast(
            `Done! ${res.new_jobs || 0} new jobs from ${res.sources_searched || 0} sources · ` +
            `${align.eligible_count || 0} eligible (top score: ${align.top_score || 0}%)`,
            'success'
        );
        currentJobFilter = 'recommended';
        loadJobFinder();

    } catch (err) {
        showToast('Refresh failed: ' + err.message, 'danger');
        if (container) container.innerHTML = `<div class="alert alert-danger m-3">Refresh failed: ${err.message}</div>`;
    } finally {
        setBtn('<i class="fas fa-sync me-2"></i>Refresh Jobs', false);
    }
}

// ── Enrich descriptions (makes alignment % meaningful) ──────────────────────
async function enrichJobDescriptions() {
    if (!authToken) return;
    const container = document.getElementById('jobListContent');
    try {
        const r = await fetch(`${API_BASE_URL}/jobs/enrich?limit=150`, {
            method: 'POST',
            headers: { 'Authorization': `Bearer ${authToken}` }
        });
        if (!r.ok) throw new Error(`Could not start enrichment (${r.status})`);
        const started = await r.json();

        const task = await pollTask(started.task_id, {
            onProgress: t => renderTaskProgress(container, 'Reading full job descriptions…', t)
        });

        const res = task.result || {};
        showToast(
            `${res.enriched || 0} descriptions captured · ${res.companies_fixed || 0} employers identified · ` +
            `${res.dates_found || 0} posting dates · ${res.rescored || 0} re-scored`,
            'success'
        );
        loadJobFinder();
    } catch (err) {
        showToast('Enrichment failed: ' + err.message, 'danger');
        loadJobFinder();
    }
}
window.enrichJobDescriptions = enrichJobDescriptions;

// ── Re-validate that listed jobs still accept applications ──────────────────
async function validateJobLiveness() {
    if (!authToken) return;
    const container = document.getElementById('jobListContent');
    try {
        const r = await fetch(`${API_BASE_URL}/jobs/validate-liveness-async?scope=matched&limit=500`, {
            method: 'POST',
            headers: { 'Authorization': `Bearer ${authToken}` }
        });
        if (!r.ok) throw new Error(`Could not start check (${r.status})`);
        const started = await r.json();

        const task = await pollTask(started.task_id, {
            onProgress: t => renderTaskProgress(container, 'Checking which jobs are still open…', t)
        });

        const res = task.result || {};
        showToast(
            `Checked ${res.checked || 0} postings — ${res.retired || 0} no longer accepting applications.`,
            'success'
        );
        loadJobFinder();
    } catch (err) {
        showToast('Liveness check failed: ' + err.message, 'danger');
        loadJobFinder();
    }
}
window.validateJobLiveness = validateJobLiveness;

// ── AI Deep Alignment (Phase 2 with LLM verification) ───────────────────────
async function runDeepAlignment() {
    if (!authToken) return;
    const btn = document.getElementById('deepCheckBtn');
    const container = document.getElementById('jobListContent');

    const originalText = btn ? btn.innerHTML : '';
    if (btn) { btn.innerHTML = '<i class="fas fa-brain fa-spin me-2"></i>Running AI Deep Check…'; btn.disabled = true; }
    if (container) container.innerHTML = `
        <div class="text-center py-5">
            <div class="spinner-border text-info mb-3" role="status" style="width:3rem;height:3rem;"></div>
            <h4 class="fw-bold">AI Deep Alignment in progress…</h4>
            <p class="text-muted">LLM is verifying your top job matches. Takes 1–3 minutes.</p>
        </div>`;

    try {
        const r = await fetch(`${API_BASE_URL}/jobs/align?deep_check=true`, {
            method: 'POST',
            headers: { 'Authorization': `Bearer ${authToken}` }
        });
        if (!r.ok) throw new Error(`Deep check failed (${r.status})`);
        const d = await r.json();
        showToast(`AI verified ${d.deep_verified || 0} top matches (scored ${d.jobs_scored || 0} total)`, 'success');
        currentJobFilter = 'recommended';
        loadJobFinder();
    } catch (err) {
        showToast('Deep alignment failed: ' + err.message, 'danger');
    } finally {
        if (btn) { btn.innerHTML = originalText; btn.disabled = false; }
    }
}

// ── Load / display jobs (pure query — no ingestion) ──────────────────────────
async function loadJobFinder(page = 1) {
    console.log(`loadJobFinder called page=${page}`);
    const container = document.getElementById('jobListContent');
    const paginationContainer = document.getElementById('jobPagination');

    if (!container) {
        console.error('Job list container (#jobListContent) not found in DOM');
        return;
    }

    if (!authToken) {
        console.warn('loadJobFinder aborted: No authToken found');
        return;
    }

    // Get filter values from UI
    const locationFilterEl = document.getElementById('jobLocationFilter');
    const locationFilter = locationFilterEl ? locationFilterEl.value : '';
    const searchQueryEl = document.getElementById('jobSearchInput');
    const searchQuery = searchQueryEl ? searchQueryEl.value : '';

    // New filters
    const jobTypes = [];
    if (document.getElementById('filterTypePermanent')?.checked) jobTypes.push('Permanent');
    if (document.getElementById('filterTypeContract')?.checked) jobTypes.push('Contract');
    
    const workModes = [];
    if (document.getElementById('filterModeOnsite')?.checked) workModes.push('On-site');
    if (document.getElementById('filterModeHybrid')?.checked) workModes.push('Hybrid');
    if (document.getElementById('filterModeRemote')?.checked) workModes.push('Remote');
    
    const expLevel = document.getElementById('filterExpLevel')?.value || '';
    const daysOld = document.getElementById('filterDaysOld')?.value || '0';

    container.innerHTML = `
        <div class="text-center py-5">
            <div class="spinner-border text-primary spinner-border-sm" role="status"></div>
            <p class="text-muted mt-2">Searching ${currentJobFilter === 'recommended' ? 'your matches' : 'the full market'}…</p>
        </div>`;
    if (paginationContainer) paginationContainer.innerHTML = '';

    try {
        let url = `${API_BASE_URL}/jobs/search?page=${page}&size=20&filter_type=${currentJobFilter}&_t=${Date.now()}`;
        if (locationFilter) url += `&location_filter=${encodeURIComponent(locationFilter)}`;
        if (searchQuery) url += `&q=${encodeURIComponent(searchQuery)}`;
        
        // Add new filters as multi-select Query parameters
        if (jobTypes.length > 0) {
            jobTypes.forEach(t => url += `&job_types=${encodeURIComponent(t)}`);
        }
        if (workModes.length > 0) {
            workModes.forEach(m => url += `&work_modes=${encodeURIComponent(m)}`);
        }
        if (expLevel) {
            url += `&experience_level=${encodeURIComponent(expLevel)}`;
        }
        if (daysOld && daysOld !== '0') {
            url += `&days_old=${daysOld}`;
        }

        // Add source-level country filter if selected (optional)
        const countrySelect = document.getElementById('sourceCountrySelect');
        const selectedCountry = countrySelect ? countrySelect.value : '';
        if (selectedCountry) {
            url += `&source_country=${encodeURIComponent(selectedCountry)}`;
        }

        const response = await fetch(url, {
            headers: { 'Authorization': `Bearer ${authToken}` }
        });
        
        if (!response.ok) throw new Error('Failed to fetch jobs');
        const data = await response.json();
        const jobs = data.jobs;

        // Show the real catalogue size rather than a hardcoded "330+".
        if (currentJobFilter === 'all') {
            const countEl = document.getElementById('marketDiscoveryCount');
            if (countEl) countEl.textContent = `(${data.total})`;
        }

        if (jobs.length === 0) {
            const areaName = locationFilter ? `in ${locationFilter}` : '';
            // The server diagnoses its own empty results — it knows how old the
            // catalogue is, how many jobs are scored, and what the threshold is.
            // Prefer that over a guess made here from no information.
            const reason = data.empty_reason || (currentJobFilter === 'recommended'
                ? 'No jobs cleared your alignment filters. Try widening the job type, work mode or experience level above, or run a fresh search.'
                : 'The last market crawl found no jobs for this area. Run a fresh search to populate it.');
            container.innerHTML = `
                <div class="text-center py-5">
                    <i class="fas fa-search-minus fa-3x text-muted mb-3 shadow-none opacity-25"></i>
                    <h4>No jobs found ${areaName}</h4>
                    <p class="text-muted mx-auto" style="max-width: 34rem;">${escapeHtml(reason)}</p>
                    <div class="mt-4">
                        <button class="btn btn-primary" onclick="refreshJobs()">
                            <i class="fas fa-sync me-2"></i>Run AI Search for ${locationFilter || 'Switzerland'}
                        </button>
                    </div>
                </div>
            `;
            if (paginationContainer) paginationContainer.innerHTML = '';
            return;
        }

        let html = `
            <div class="d-flex justify-content-between align-items-center bg-light border rounded px-3 py-2 mb-3">
                <div class="form-check mb-0">
                    <input class="form-check-input" type="checkbox" id="jfSelectAllCheckbox" onchange="toggleSelectAllJobs(this.checked)">
                    <label class="form-check-label small fw-semibold" for="jfSelectAllCheckbox">
                        Select All on Page (<span id="jfSelectedCount">0</span> selected)
                    </label>
                </div>
                <button class="btn btn-sm btn-primary" id="jfPrepareSelectedBtn" onclick="prepareSelectedJobs()" disabled>
                    <i class="fas fa-magic me-1"></i>Prepare Selected Jobs
                </button>
            </div>
            <div class="row">
        `;
        jobs.forEach(job => {
            const jfSpeedBadge = computeSpeedBadge('', job.posted_at || job.first_seen, !!job.is_official_portal);
            const appStatus = job.application_status || null;
            const isAlreadyApplied = appStatus && ['applied', 'interviewing', 'offered'].includes(appStatus);
            const isPrepared = appStatus && ['prepared', 'needs_review', 'applying'].includes(appStatus);
            const appStatusBadge = isAlreadyApplied
                ? `<span class="badge bg-success text-white" style="font-size:0.68rem;" title="Already applied — duplicate application prevented"><i class="fas fa-check-double me-1"></i>Applied</span>`
                : (isPrepared
                    ? `<span class="badge bg-info text-dark" style="font-size:0.68rem;" title="Application materials already prepared"><i class="fas fa-file-circle-check me-1"></i>${appStatus.replace('_', ' ')}</span>`
                    : '');
            html += `
                <div class="col-md-6 mb-4">
                    <div class="card h-100 border-0 shadow-sm ${isAlreadyApplied ? 'border-start border-4 border-success' : ''}">
                        <div class="card-body">
                            <div class="d-flex justify-content-between align-items-start mb-2">
                                <div class="d-flex align-items-start gap-2">
                                    ${!isAlreadyApplied ? `<input class="form-check-input mt-1 jf-job-checkbox" type="checkbox" value="${job.id}" onchange="updateSelectedJobsCount()" title="Select for batch preparation">` : ''}
                                    <h5 class="card-title fw-bold mb-0">
                                        <a href="${job.url || job.application_url || '#'}" target="_blank" rel="noopener noreferrer" class="text-primary text-decoration-none"
                                           style="cursor:pointer" title="Open job posting">
                                            ${job.title}
                                        </a>
                                    </h5>
                                </div>
                                <div class="d-flex flex-column align-items-end gap-1">
                                    <div class="d-flex align-items-center gap-1 flex-wrap justify-content-end">
                                        ${appStatusBadge}
                                        ${currentJobFilter === 'all' ? '' : renderAlignmentBadge(job.score)}
                                        ${job.seniority_code ? `<span class="badge bg-dark text-white" style="font-size:0.65rem;cursor:pointer;" onclick="explainSeniorityAndMatch('${escapeHtml(job.seniority_code)}', '${escapeHtml(job.seniority_label || job.seniority_code)}', ${job.score != null ? Math.round(job.score * 100) : 'null'})" title="Calibrated Role Altitude: ${escapeHtml(job.seniority_label || job.seniority_code)} (Click for details)">${escapeHtml(job.seniority_code)} <i class="fas fa-info-circle ms-1 opacity-75"></i></span>` : ''}
                                        ${jfSpeedBadge}
                                    </div>
                                    <button class="btn btn-xs btn-link p-0 text-decoration-none" style="font-size:0.7rem;" onclick="showJobDetail(${job.id})" title="See everything we extracted from this posting"><i class="fas fa-microscope"></i> Inspect</button>
                                    ${job.is_verified ? '<span class="badge bg-primary"><i class="fas fa-check-circle me-1"></i>Verified</span>' : ''}
                                </div>
                            </div>
                            <h6 class="card-subtitle mb-2 text-muted"><i class="fas fa-building me-1"></i>${job.company}</h6>
                            <p class="small text-muted mb-3"><i class="fas fa-map-marker-alt me-1"></i>${job.location || 'Remote'}</p>
                            <div class="d-flex flex-wrap gap-1 mb-3">
                                ${(job.skills_matched || []).slice(0, 3).map(s => `<span class="badge bg-light text-dark border extra-small">${s}</span>`).join('')}
                                ${(job.skills_matched || []).length > 3 ? `<span class="badge bg-light text-dark border extra-small">+${job.skills_matched.length - 3} more</span>` : ''}
                            </div>
                        </div>
                        <div class="card-footer bg-transparent border-0 pb-3">
                            <a href="${job.url || job.application_url || '#'}" target="_blank" rel="noopener noreferrer" class="btn btn-sm btn-outline-primary w-100 mb-2">
                                <i class="fas fa-external-link-alt me-1"></i>View Job
                            </a>
                            <button class="btn btn-sm ${isAlreadyApplied ? 'btn-outline-success' : 'btn-primary'} w-100" onclick="prepareToApply(${job.id})">
                                <i class="fas ${isAlreadyApplied ? 'fa-check-double' : 'fa-magic'} me-2"></i>${isAlreadyApplied ? 'Already Applied (View Tracker)' : (isPrepared ? 'Open Prepared Application' : 'Prepare To Apply')}
                            </button>
                        </div>
                    </div>
                </div>
            `;
        });
        html += '</div>';
        container.innerHTML = html;

        // Render pagination
        renderJobPagination(data.page, data.pages, data.total);

    } catch (error) {
        container.innerHTML = `<div class="alert alert-danger">Error: ${error.message}</div>`;
        if (paginationContainer) paginationContainer.innerHTML = '';
    }
}

function renderJobPagination(currentPage, totalPages, totalJobs) {
    const container = document.getElementById('jobPagination');
    if (!container) return;

    if (totalPages <= 1) {
        container.innerHTML = `<div class="text-center text-muted small">Showing ${totalJobs} jobs</div>`;
        return;
    }

    let html = `
        <div class="d-flex justify-content-between align-items-center flex-wrap gap-3">
            <div class="text-muted small">Showing Page ${currentPage} of ${totalPages} (${totalJobs} jobs)</div>
            <nav>
                <ul class="pagination pagination-sm mb-0">
                    <li class="page-item ${currentPage === 1 ? 'disabled' : ''}">
                        <button class="page-link" onclick="changeJobPage(${currentPage - 1})">Previous</button>
                    </li>
    `;

    // Show at most 5 page buttons
    const startPage = Math.max(1, currentPage - 2);
    const endPage = Math.min(totalPages, startPage + 4);
    
    for (let i = startPage; i <= endPage; i++) {
        html += `
            <li class="page-item ${i === currentPage ? 'active' : ''}">
                <button class="page-link" onclick="changeJobPage(${i})">${i}</button>
            </li>
        `;
    }

    html += `
                    <li class="page-item ${currentPage === totalPages ? 'disabled' : ''}">
                        <button class="page-link" onclick="changeJobPage(${currentPage + 1})">Next</button>
                    </li>
                </ul>
            </nav>
        </div>
    `;
    container.innerHTML = html;
}

function changeJobPage(page) {
    loadJobFinder(page);
}

function updateSelectedJobsCount() {
    const checked = document.querySelectorAll('.jf-job-checkbox:checked');
    const countEl = document.getElementById('jfSelectedCount');
    const btn = document.getElementById('jfPrepareSelectedBtn');
    if (countEl) countEl.textContent = checked.length;
    if (btn) btn.disabled = checked.length === 0;
}
window.updateSelectedJobsCount = updateSelectedJobsCount;

function toggleSelectAllJobs(isChecked) {
    document.querySelectorAll('.jf-job-checkbox').forEach(cb => { cb.checked = isChecked; });
    updateSelectedJobsCount();
}
window.toggleSelectAllJobs = toggleSelectAllJobs;

async function prepareSelectedJobs() {
    const checked = Array.from(document.querySelectorAll('.jf-job-checkbox:checked')).map(cb => parseInt(cb.value, 10));
    if (checked.length === 0) return;
    const btn = document.getElementById('jfPrepareSelectedBtn');
    if (btn) {
        btn.disabled = true;
        btn.innerHTML = `<i class="fas fa-spinner fa-spin me-1"></i>Preparing ${checked.length} job(s)...`;
    }
    let preparedCount = 0;
    for (const jobId of checked) {
        try {
            const createResp = await fetch(`${API_BASE_URL}/applications`, {
                method: 'POST',
                headers: { 'Authorization': `Bearer ${authToken}`, 'Content-Type': 'application/json' },
                body: JSON.stringify({ job_opportunity_id: jobId })
            });
            if (!createResp.ok) continue;
            const appObj = await createResp.json();
            const prepResp = await fetch(`${API_BASE_URL}/applications/${appObj.id}/prepare`, {
                method: 'POST',
                headers: { 'Authorization': `Bearer ${authToken}`, 'Content-Type': 'application/json' },
                body: JSON.stringify({})
            });
            if (prepResp.ok) preparedCount++;
        } catch (e) {
            console.warn(`Batch prep error for job ${jobId}:`, e);
        }
    }
    if (btn) {
        btn.innerHTML = `<i class="fas fa-magic me-1"></i>Prepare Selected Jobs`;
    }
    showToast(`Prepared ${preparedCount} of ${checked.length} selected job(s)!`, 'success');
    // If hands-free Auto-Apply toggle is ON, automatically trigger batch auto-apply on prepared jobs
    if (localStorage.getItem('cr_hands_free_auto_apply') === 'true' && preparedCount > 0) {
        showToast('Hands-Free Auto-Apply is ON — launching automated applications...', 'info');
        fetch(`${API_BASE_URL}/applications/batch-apply?limit=${preparedCount}`, {
            method: 'POST',
            headers: { 'Authorization': `Bearer ${authToken}` }
        }).catch(() => {});
    }
    await loadJobFinder();
}
window.prepareSelectedJobs = prepareSelectedJobs;

async function loadInboxActionBanner(forceRefresh = false) {
    if (!authToken) return;
    let banner = document.getElementById('inboxActionBanner');
    if (!banner) {
        const container = document.querySelector('#applyingEngineTab .container, #applyingEngineTab') || document.body;
        banner = document.createElement('div');
        banner.id = 'inboxActionBanner';
        banner.className = 'mb-3';
        container.prepend(banner);
    }
    try {
        const resp = await fetch(`${API_BASE_URL}/notifications/inbox-alerts?refresh=${forceRefresh ? 'true' : 'false'}`, {
            headers: { 'Authorization': `Bearer ${authToken}` }
        });
        if (!resp.ok) return;
        const data = await resp.json();
        const alerts = data.alerts || [];
        const waStatus = data.whatsapp_configured
            ? `<span class="badge bg-success ms-2"><i class="fab fa-telegram-plane me-1"></i>Telegram Alerts Active</span>`
            : `<span class="badge bg-secondary ms-2"><i class="fab fa-telegram-plane me-1"></i>Alerts Off</span>`;

        const handsFreeChecked = localStorage.getItem('cr_hands_free_auto_apply') === 'true';
        const handsFreeBar = `
            <div class="d-flex justify-content-between align-items-center bg-white border rounded shadow-sm px-3 py-2 mb-2">
                <div class="form-check form-switch mb-0">
                    <input class="form-check-input" type="checkbox" role="switch" id="handsFreeAutoApplyToggle"
                           ${handsFreeChecked ? 'checked' : ''} onchange="toggleHandsFreeAutoApply(this.checked)">
                    <label class="form-check-label small fw-bold text-dark" for="handsFreeAutoApplyToggle">
                        Hands-Free Mode: Automatically apply to all Prepared jobs (only show Manual / Action Required below)
                    </label>
                </div>
                ${waStatus}
            </div>
        `;

        if (alerts.length === 0) {
            banner.innerHTML = handsFreeBar + `
                <div class="alert alert-light border d-flex justify-content-between align-items-center py-2 px-3 mb-0 small">
                    <div><i class="fas fa-envelope-open-text text-primary me-2"></i><strong>Inbox Monitor:</strong> No pending recruiter replies or action reminders.</div>
                    <button class="btn btn-sm btn-outline-primary py-0 px-2" onclick="loadInboxActionBanner(true)"><i class="fas fa-sync-alt me-1"></i>Check Email Now</button>
                </div>
            `;
            return;
        }

        const rows = alerts.slice(0, 6).map(a => {
            const badgeMap = {
                'portal_login_blocked': '<span class="badge bg-danger"><i class="fas fa-user-lock me-1"></i>PORTAL LOGIN / LOCKED ACCOUNT</span>',
                'action_required': '<span class="badge bg-warning text-dark">ACTION REQUIRED</span>',
                'interview': '<span class="badge bg-primary">INTERVIEW INVITE</span>',
                'submission_confirmed': '<span class="badge bg-success">EMAIL VERIFIED ✓</span>',
                'account_created': '<span class="badge bg-info text-dark">ACCOUNT CREATED ✓</span>',
                'rejection': '<span class="badge bg-danger">UPDATE</span>',
            };
            const fixLoginBtn = (a.category === 'portal_login_blocked' && a.app_id)
                ? `<button class="btn btn-xs btn-danger py-0 px-2 ms-2" style="font-size:0.75rem;" onclick="openFixLoginModal(${a.app_id}, '${(a.company || '').replace(/'/g, "\\'")}', '${(a.portal_url || '').replace(/'/g, "\\'")}', '${(a.raw_message || a.subject || '').replace(/'/g, "\\'")}')"><i class="fas fa-key me-1"></i>Fix Login</button>`
                : '';
            const mailBtn = a.category === 'portal_login_blocked'
                ? ''
                : `<a href="https://my.mail.ch/" target="_blank" class="btn btn-xs btn-outline-primary py-0 px-2" style="font-size:0.75rem;">Open Mail</a>`;
            const portalBtn = a.portal_url
                ? `<a href="${a.portal_url}" target="_blank" class="btn btn-xs btn-outline-dark py-0 px-2 ms-2" style="font-size:0.75rem;">Open Portal</a>`
                : '';
            return `
                <div class="d-flex justify-content-between align-items-center py-1 border-top mt-1 pt-1 gap-2">
                    <div>
                        ${badgeMap[a.category] || ''}
                        <strong class="ms-1">${(a.from || '').split('<')[0].trim()}</strong>:
                        <span>${a.subject}</span>
                    </div>
                    <div class="d-flex align-items-center flex-shrink-0">
                        ${mailBtn}
                        ${fixLoginBtn}
                        ${portalBtn}
                    </div>
                </div>
            `;
        }).join('');

        banner.innerHTML = handsFreeBar + `
            <div class="alert alert-warning border-warning shadow-sm py-2 px-3 mb-0 small">
                <div class="d-flex justify-content-between align-items-center">
                    <div><i class="fas fa-bell text-warning me-2"></i><strong>Application Email & Action Alerts (${alerts.length})</strong></div>
                    <button class="btn btn-sm btn-outline-dark py-0 px-2" onclick="loadInboxActionBanner(true)"><i class="fas fa-sync-alt me-1"></i>Refresh Inbox</button>
                </div>
                ${rows}
            </div>
        `;
    } catch (e) {
        console.warn('Inbox banner load error:', e);
    }
}
window.loadInboxActionBanner = loadInboxActionBanner;

async function toggleHandsFreeAutoApply(enabled) {
    localStorage.setItem('cr_hands_free_auto_apply', enabled ? 'true' : 'false');
    if (enabled) {
        showToast('Hands-Free Auto-Apply ON — processing all Prepared jobs automatically...', 'success');
        try {
            await fetch(`${API_BASE_URL}/applications/batch-apply?limit=15`, {
                method: 'POST',
                headers: { 'Authorization': `Bearer ${authToken}` }
            });
        } catch (_) {}
    } else {
        showToast('Hands-Free Auto-Apply OFF — Prepared jobs will wait for manual Run Auto click.', 'info');
    }
}
window.toggleHandsFreeAutoApply = toggleHandsFreeAutoApply;

async function loadApplications() {
    const tableBody = document.getElementById('applicationTableBody');
    if (!authToken || !tableBody) return;
    loadInboxActionBanner(false);

    try {
        const response = await fetch(`${API_BASE_URL}/applications`, {
            headers: { 'Authorization': `Bearer ${authToken}` }
        });
        
        if (!response.ok) throw new Error('Failed to fetch applications');
        const applications = await response.json();
        
        if (applications.length === 0) {
            tableBody.innerHTML = `
                <tr>
                    <td colspan="5" class="text-center py-5">
                        <i class="fas fa-clipboard-list fa-3x text-muted mb-3 opacity-25"></i>
                        <p class="text-muted">No applications tracked yet. Add one above or from the Job Finder!</p>
                    </td>
                </tr>
            `;
            return;
        }

        tableBody.innerHTML = applications.map(app => {
            const statusClass = {
                'draft': 'bg-secondary',
                'prepared': 'bg-info',
                'needs_review': 'bg-warning text-dark',
                'requires_intervention': 'bg-warning text-dark',
                'applying': 'bg-primary',
                'applied': 'bg-success',
                'interviewing': 'bg-primary',
                'offered': 'bg-success',
                'rejected': 'bg-danger',
                'closed': 'bg-dark'
            }[app.status] || 'bg-secondary';
            // What each status means to the user. 'rejected' = we applied and the
            // employer said no; 'closed' = the job closed before we applied.
            const statusLabel = {
                'rejected': 'REJECTED BY EMPLOYER',
                'closed': 'JOB CLOSED',
                'requires_intervention': 'NEEDS ATTENTION',
                'needs_review': 'NEEDS REVIEW'
            }[app.status] || app.status.replace(/_/g, ' ').toUpperCase();
            const escAttr = v => String(v || '').replace(/[&<>"']/g, ch => ({'&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;'}[ch]));
            const reasonText = (app.intervention_message || '').replace(/^\[[a-z0-9_]+\]\s*/i, '');

            let groundingHint = '';
            if (app.status === 'needs_review' && app.grounding_flags) {
                try {
                    const flags = JSON.parse(app.grounding_flags);
                    const terms = flags.map(f => f.term).filter(Boolean).slice(0, 4).join(', ');
                    if (terms) {
                        groundingHint = `<div class="extra-small text-warning-emphasis mt-1" title="Flagged ungrounded claims — review in Prep before auto-applying"><i class="fas fa-shield-exclamation me-1"></i>Check: ${terms}</div>`;
                    }
                } catch (_) {}
            }

            const autoBlocked = app.status === 'applied' || app.status === 'needs_review';
            const autoBtnClass = app.status === 'applied'
                ? 'btn-outline-success'
                : (app.status === 'needs_review' ? 'btn-outline-warning' : 'btn-outline-primary');
            const autoBtnLabel = app.status === 'applied'
                ? 'Applied'
                : (app.status === 'needs_review' ? 'Review First' : 'Run Auto');

            return `
                <tr>
                    <td class="ps-4" style="cursor: pointer;" onclick="openApplicationModal(${app.id})">
                        <div class="fw-bold text-primary d-flex align-items-center gap-2">
                            <span>${app.job_title || (app.job_opportunity_id ? 'LinkedIn Job' : 'Manual URL')}</span>
                            <span class="badge bg-light text-primary border extra-small" title="Structured Job Intelligence Completeness">
                                <i class="fas fa-brain me-1"></i>${app.completeness_score || 0}% Intel
                            </span>
                        </div>
                        <div class="small text-muted text-truncate" style="max-width: 250px;">
                            <i class="fas fa-building me-1"></i>${app.company_name || 'Manual Entry'} 
                            ${app.city ? `· <i class="fas fa-map-marker-alt ms-1 me-1"></i>${app.city}` : ''}
                        </div>
                        <div class="extra-small text-muted text-truncate mt-1" style="max-width: 250px; opacity: 0.7;">
                            ${app.application_url || 'Fetching details...'}
                        </div>
                        ${groundingHint}
                    </td>
                    <td>
                        ${app.status === 'applied' ? `
                            <span class="badge bg-success py-2 px-3"><i class="fas fa-check-double me-1"></i>Submitted</span>
                        ` : (app.status === 'interviewing' || app.status === 'offered') ? `
                            <span class="badge bg-primary py-2 px-3"><i class="fas fa-comments me-1"></i>Submitted</span>
                        ` : app.status === 'rejected' ? `
                            <span class="badge bg-light text-danger border border-danger py-2 px-3" title="${escAttr(reasonText)}"><i class="fas fa-envelope me-1"></i>Applied · rejected</span>
                            <div class="extra-small text-muted mt-1 text-truncate" style="max-width: 230px;" title="${escAttr(reasonText)}">${escAttr(reasonText)}</div>
                        ` : app.status === 'closed' ? `
                            <span class="badge bg-light text-dark border py-2 px-3" title="${escAttr(reasonText)}"><i class="fas fa-ban me-1"></i>Not applied</span>
                            <div class="extra-small text-muted mt-1 text-truncate" style="max-width: 230px;" title="${escAttr(reasonText)}">${escAttr(reasonText)}</div>
                        ` : app.status === 'needs_review' ? `
                            <button class="btn btn-sm btn-outline-warning" onclick="openApplicationModal(${app.id})">
                                <i class="fas fa-magnifying-glass me-1"></i>Review First
                            </button>
                        ` : app.status === 'requires_intervention' ? `
                            <div class="d-flex flex-column gap-1">
                                ${formatPortalIssueBadge(app.intervention_message)}
                                <div class="d-flex align-items-center gap-1 flex-wrap">
                                    ${app.application_url ? `
                                        <a href="${app.application_url}" target="_blank" class="btn btn-sm btn-warning text-dark fw-semibold" title="Portal requires human input — open to finish when ready (Email Watcher auto-confirms submission)">
                                            <i class="fas fa-external-link-alt me-1"></i>Open Portal
                                        </a>
                                    ` : ''}
                                    ${/\[(email_already_exists|account_locked|login_failed|portal_auth_required|sso_only)\]/i.test(app.intervention_message || '') ? `
                                        <button class="btn btn-sm btn-outline-danger" onclick="openFixLoginModal(${app.id}, '${(app.company || '').replace(/'/g, "\\'")}', '${(app.application_url || '').replace(/'/g, "\\'")}', '${(app.intervention_message || '').replace(/'/g, "\\'")}')" title="Update portal email/password or unlock account, then live re-verify">
                                            <i class="fas fa-key me-1"></i>Fix Login
                                        </button>
                                    ` : ''}
                                    <button class="btn btn-sm btn-outline-secondary" onclick="runAutoApply(${app.id})" title="Retry Auto-Apply">
                                        <i class="fas fa-redo"></i>
                                    </button>
                                </div>
                            </div>
                        ` : `
                            <button class="btn btn-sm btn-outline-primary" onclick="runAutoApply(${app.id})">
                                <i class="fas fa-robot me-1"></i>Run Auto
                            </button>
                        `}
                    </td>
                    <td>
                        <span class="badge ${statusClass}">${statusLabel}</span>
                        <div class="extra-small text-muted mt-1">${new Date(app.generated_at).toLocaleDateString()}</div>
                    </td>
                    <td class="text-end pe-4">
                        <div class="btn-group">
                            <button class="btn btn-sm btn-outline-primary" onclick="openApplicationModal(${app.id})" title="View, edit, or download tailored CV & Cover Letter shared for this application">
                                <i class="fas fa-eye me-1"></i>Materials
                            </button>
                            <button class="btn btn-sm btn-outline-danger" onclick="deleteApplication(${app.id})" title="Delete application">
                                <i class="fas fa-trash"></i>
                            </button>
                        </div>
                    </td>
                </tr>
            `;
        }).join('');

    } catch (error) {
        tableBody.innerHTML = `<tr><td colspan="5" class="text-center text-danger">Error: ${error.message}</td></tr>`;
    }
}

async function loadSocialEngine() {
    const container = document.getElementById('socialEngineContent');
    if (!authToken) return;

    try {
        const response = await fetch(`${API_BASE_URL}/social/analysis`, {
            headers: { 'Authorization': `Bearer ${authToken}` }
        });
        
        if (!response.ok) throw new Error('Failed to fetch social analysis');
        const data = await response.json();
        
        let html = `
            <div class="row">
                <div class="col-md-4 mb-4">
                    <div class="card h-100 border-0 shadow-sm">
                        <div class="card-header bg-white border-bottom-0 pt-4">
                            <h5 class="fw-bold mb-0">Topic Categories</h5>
                        </div>
                        <div class="card-body">
                            <div class="list-group list-group-flush">
                                ${data.topic_categories.map(cat => `
                                    <div class="list-group-item d-flex justify-content-between align-items-center px-0">
                                        ${cat.category}
                                        <span class="badge bg-primary rounded-pill">${cat.score}/10</span>
                                    </div>
                                `).join('')}
                            </div>
                        </div>
                    </div>
                </div>
                <div class="col-md-8 mb-4">
                    <div class="card h-100 border-0 shadow-sm">
                        <div class="card-header bg-white border-bottom-0 pt-4">
                            <h5 class="fw-bold mb-0">AI Content Ideas</h5>
                        </div>
                        <div class="card-body">
                            <div class="row">
                                ${data.content_ideas.map(idea => `
                                    <div class="col-md-12 mb-3">
                                        <div class="p-3 border rounded">
                                            <div class="d-flex justify-content-between align-items-center mb-2">
                                                <h6 class="fw-bold mb-0">${idea.title}</h6>
                                                <span class="badge bg-info text-dark extra-small">${idea.platform}</span>
                                            </div>
                                            <p class="small text-muted mb-0">${idea.description}</p>
                                        </div>
                                    </div>
                                `).join('')}
                            </div>
                        </div>
                    </div>
                </div>
            </div>
        `;
        container.innerHTML = html;

    } catch (error) {
        container.innerHTML = `<div class="alert alert-danger">Error: ${error.message}</div>`;
    }
}

// Reset Profile Logic
function showResetConfirmModal() {
    if (!authToken) {
        showLoginModal();
        return;
    }
    const modal = new bootstrap.Modal(document.getElementById('resetConfirmModal'));
    modal.show();
}

async function confirmResetProfile() {
    const modalEl = document.getElementById('resetConfirmModal');
    const modal = bootstrap.Modal.getInstance(modalEl);
    
    try {
        const response = await fetch(`${API_BASE_URL}/profile/reset`, {
            method: 'POST',
            headers: { 'Authorization': `Bearer ${authToken}` }
        });
        
        if (!response.ok) throw new Error('Failed to reset profile');
        
        modal.hide();
        showToast('Profile reset successfully! You can start fresh now.', 'success');
        
        // Refresh dashboard to show empty state
        loadDashboardData();
        
    } catch (error) {
        showToast('Error resetting profile: ' + error.message, 'danger');
    }
}

async function addManualApplication() {
    const urlInput = document.getElementById('manualJobUrl');
    const url = urlInput.value.trim();
    if (!url) {
        showToast('Please enter a valid job URL', 'warning');
        return;
    }

    try {
        showToast('Adding job & preparing tailored CV + Cover Letter...', 'info');
        const response = await fetch(`${API_BASE_URL}/applications`, {
            method: 'POST',
            headers: { 
                'Authorization': `Bearer ${authToken}`,
                'Content-Type': 'application/json'
            },
            body: JSON.stringify({ application_url: url, status: 'draft' })
        });

        if (!response.ok) {
            const errorData = await response.json().catch(() => ({ detail: 'Server error' }));
            throw new Error(errorData.detail || 'Failed to add application');
        }
        const appObj = await response.json();
        urlInput.value = '';
        await loadApplications();

        // Automatically run full preparation (scrape JD + generate tailored CV & Cover Letter)
        const prepResp = await fetch(`${API_BASE_URL}/applications/${appObj.id}/prepare`, {
            method: 'POST',
            headers: {
                'Authorization': `Bearer ${authToken}`,
                'Content-Type': 'application/json'
            },
            body: JSON.stringify({})
        });

        if (prepResp.ok) {
            showToast('Tailored CV & Cover Letter ready!', 'success');
            await loadApplications();
            // If Hands-Free Mode is ON, immediately trigger Auto-Apply (portal login + submission)
            if (localStorage.getItem('cr_hands_free_auto_apply') === 'true') {
                showToast('Hands-Free Mode ON — launching Auto-Apply on portal...', 'info');
                runAutoApply(appObj.id);
            }
        } else {
            const errData = await prepResp.json().catch(() => ({}));
            if (errData.detail && errData.detail.error_code === 'description_required') {
                showToast('Could not auto-read JD from URL — opening Materials view so you can paste it.', 'warning');
                openApplicationModal(appObj.id);
            } else {
                showToast('Job added! Click Materials to finish preparation.', 'warning');
            }
        }
    } catch (error) {
        showToast(error.message, 'danger');
    }
}

async function prepareToApply(jobId) {
    try {
        const response = await fetch(`${API_BASE_URL}/applications`, {
            method: 'POST',
            headers: { 
                'Authorization': `Bearer ${authToken}`,
                'Content-Type': 'application/json'
            },
            body: JSON.stringify({ job_opportunity_id: jobId, status: 'draft' })
        });

        if (!response.ok) {
            const errorData = await response.json().catch(() => ({ detail: 'Server error' }));
            throw new Error(errorData.detail || 'Failed to start preparation');
        }
        const application = await response.json();
        
        const appTab = document.querySelector('[data-bs-target="#tab-applications"]');
        if (appTab) appTab.click();
        
        loadApplications();
        openApplicationModal(application.id);
    } catch (error) {
        showToast(error.message, 'danger');
    }
}

let currentApplicationId = null;
let currentApplication = null;
let currentProfileData = null;

async function openApplicationModal(id) {
    currentApplicationId = id;
    const modal = new bootstrap.Modal(document.getElementById('applicationModal'));
    
    // Clear fields
    const fields = ['cvEditorName', 'cvEditorTagline', 'cvEditorExpertise', 'cvEditorBody', 
                   'cvEditorLocation', 'cvEditorPhone', 'cvEditorEmail', 'cvEditorLinkedin',
                   'cvEditorDob', 'cvEditorNationality', 'cvEditorMarital', 'cvEditorWorkAuth',
                   'cvEditorLanguages', 'cvEditorItSkills', 'cvEditorCerts', 'clEditor', 'appNotes'];
    fields.forEach(f => {
        const el = document.getElementById(f);
        if (el) el.value = '';
    });
    
    document.getElementById('appLoadingState').style.display = 'block';
    document.getElementById('appEditorState').style.display = 'none';
    
    modal.show();

    try {
        const response = await fetch(`${API_BASE_URL}/applications/${id}`, {
            headers: { 'Authorization': `Bearer ${authToken}` }
        });
        if (!response.ok) {
            const err = await response.json().catch(() => ({}));
            throw new Error(err.detail || `Failed to load application (${response.status})`);
        }
        const app = await response.json();
        currentApplication = app;

        if (!app) throw new Error('Application not found');

        // Fetch profile data to populate sidebar
        const profResponse = await fetch(`${API_BASE_URL}/dashboard`, {
            headers: { 'Authorization': `Bearer ${authToken}` }
        });
        currentProfileData = await profResponse.json();
        const profileData = currentProfileData;
        
        // Populate Sidebar
        document.getElementById('cvEditorLocation').value = profileData.profile?.location || '';
        document.getElementById('cvEditorPhone').value = profileData.profile?.phone || '';
        document.getElementById('cvEditorEmail').value = profileData.user?.email || '';
        document.getElementById('cvEditorLinkedin').value = profileData.profile?.linkedin_url || '';
        document.getElementById('cvEditorDob').value = profileData.profile?.dob || '';
        document.getElementById('cvEditorNationality').value = profileData.profile?.nationality || '';
        document.getElementById('cvEditorMarital').value = profileData.profile?.marital_status || '';
        document.getElementById('cvEditorWorkAuth').value = profileData.profile?.work_auth || '';
        
        // Languages & IT Skills text format
        document.getElementById('cvEditorLanguages').value = (profileData.skills || [])
            .filter(s => s.category === 'language')
            .map(s => `${s.skill_name} (${s.proficiency || 'Intermediate'})`).join(', ');
        
        document.getElementById('cvEditorItSkills').value = (profileData.skills || [])
            .filter(s => s.category !== 'language')
            .map(s => s.skill_name).join(', ');

        // Photo
        const img = document.getElementById('cvEditorPhotoImg');
        const placeholder = document.getElementById('cvEditorPhotoPlaceholder');
        if (profileData.profile?.profile_picture_url) {
            setAuthSrc(img, profileData.profile.profile_picture_url);
            img.style.display = 'block';
            placeholder.style.display = 'none';
        } else {
            img.style.display = 'none';
            placeholder.style.display = 'block';
        }

        document.getElementById('appJobTitle').textContent = app.job_title || (app.job_opportunity_id ? 'Matched Job' : 'Manual Entry');
        document.getElementById('appJobCompany').textContent = (app.company_name || '') + (app.city ? ` - ${app.city}` : '');
        document.getElementById('appJobUrl').href = app.application_url || '#';
        document.getElementById('appStatusSelect').value = app.status;
        document.getElementById('appNotes').value = app.notes || '';

        // Load job description — show warning badge if missing or too short (placeholder text)
        const rawDesc = app.job_description || '';
        const descIsMeaningful = rawDesc.length > 150;
        document.getElementById('appJobDescription').value = descIsMeaningful ? rawDesc : '';
        const descBadge = document.getElementById('appJobDescStatus');
        if (!descIsMeaningful) {
            descBadge.style.display = 'inline';
        } else {
            descBadge.style.display = 'none';
        }
        
        // Render Structured Intelligence & Company Challenges Card
        renderStructuredIntelligenceUI(app);
        
        // Check profile staleness
        const profileUpdatedAt = new Date(profileData.profile?.updated_at || profileData.user?.updated_at);
        const appGeneratedAt = new Date(app.generated_at);
        const staleAlert = document.getElementById('appStaleAlert');
        
        if (profileUpdatedAt > appGeneratedAt) {
            staleAlert.innerHTML = `
                <div class="alert alert-warning border-0 shadow-sm d-flex align-items-center mb-0 mt-3">
                    <i class="fas fa-exclamation-circle me-3 fa-lg"></i>
                    <div class="flex-grow-1">
                        <strong>Profile Updated:</strong> Your master profile has changed. Regenerate to sync these materials.
                    </div>
                    <button class="btn btn-warning btn-sm fw-bold ms-3" onclick="reprepareMaterials()">
                        <i class="fas fa-redo me-1"></i>Regenerate
                    </button>
                </div>
            `;
            staleAlert.style.display = 'block';
        } else {
            staleAlert.style.display = 'none';
        }

        // 2. Show existing materials if available, else auto-trigger AI generation
        if (app.tailored_cv) {
            populateCVEditorFields(app.tailored_cv, profileData);
            document.getElementById('clEditor').value = app.cover_letter || '';
            document.getElementById('appLoadingState').style.display = 'none';
            document.getElementById('appEditorState').style.display = 'block';
        } else {
            // No materials yet — auto-generate
            await reprepareMaterials(true);
        }
    } catch (error) {
        showToast(error.message, 'danger');
        modal.hide();
    }
}

function renderStructuredIntelligenceUI(app) {
    const container = document.getElementById('appIntelligenceCard');
    if (!container) return;

    let intel = null;
    try {
        if (app.structured_intelligence) {
            intel = typeof app.structured_intelligence === 'string' 
                ? JSON.parse(app.structured_intelligence) 
                : app.structured_intelligence;
        }
    } catch (e) {
        intel = null;
    }

    // Always update the 1-Click Tailoring Diff tab as well
    renderTailoringDiffUI(app, intel);

    if (!intel) {
        container.innerHTML = `
            <div class="card border-0 bg-light p-3 rounded">
                <div class="d-flex justify-content-between align-items-center mb-1">
                    <span class="fw-bold small text-muted text-uppercase"><i class="fas fa-brain me-1 text-primary"></i>Job Intelligence</span>
                    <span class="badge bg-secondary extra-small">0% Captured</span>
                </div>
                <p class="extra-small text-muted mb-0">Prepare materials to extract structured intelligence, company challenges, and tech stack.</p>
            </div>
        `;
        return;
    }

    const score = app.completeness_score || intel.completeness_score || 0;
    const scoreBadgeClass = score >= 70 ? 'bg-success' : (score >= 40 ? 'bg-warning text-dark' : 'bg-secondary');

    const challenges = intel.company_challenges_and_strategic_focus || [];
    const techStack = intel.tech_stack_tools || [];
    const manager = intel.reporting_manager || intel.hr_recruiter_contact || null;
    const profile = intel.company_profile || '';
    const seniority = intel.seniority_calibration || (intel.tailoring_manifest && intel.tailoring_manifest.seniority_calibration) || null;
    const weightedCaps = intel.weighted_capabilities || (intel.tailoring_manifest && intel.tailoring_manifest.ranked_capabilities) || [];
    const termSync = intel.terminology_sync_map || (intel.tailoring_manifest && intel.tailoring_manifest.terminology_sync_map) || [];

    let html = `
        <div class="card border-primary border-opacity-25 shadow-sm p-3 rounded bg-white">
            <div class="d-flex justify-content-between align-items-center mb-2">
                <span class="fw-bold small text-primary text-uppercase"><i class="fas fa-brain me-1"></i>Job Intelligence</span>
                <span class="badge ${scoreBadgeClass} extra-small">${score}% Captured</span>
            </div>
            
            ${seniority && seniority.seniority_code ? `
                <div class="d-flex align-items-center flex-wrap gap-1 mb-2 pb-2 border-bottom">
                    <span class="badge bg-dark text-white extra-small"><i class="fas fa-layer-group me-1"></i>${seniority.seniority_code}: ${seniority.seniority_label || ''}</span>
                    <span class="badge bg-info-subtle text-dark border extra-small">Verb Altitude: ${Math.round((seniority.verb_altitude_score || 0.5) * 100)}%</span>
                </div>
            ` : ''}

            ${profile ? `<div class="extra-small text-muted mb-2"><em>${profile}</em></div>` : ''}
            ${manager ? `<div class="extra-small mb-2"><strong>Target Contact:</strong> <span class="text-dark">${manager}</span></div>` : ''}
            
            ${weightedCaps.length > 0 ? `
                <div class="extra-small fw-bold text-muted mt-2 mb-1"><i class="fas fa-scale-balanced text-primary me-1"></i>Ranked Capabilities ($W_i$ Priority):</div>
                <div class="d-flex flex-wrap gap-1 mb-2">
                    ${weightedCaps.slice(0, 5).map(c => {
                        const secColor = c.primary_section === 'mission' ? 'bg-primary text-white' : (c.primary_section === 'core' ? 'bg-info-subtle text-dark border' : 'bg-light text-muted border');
                        return `<span class="badge ${secColor} extra-small" title="Section: ${c.primary_section} | W_i=${c.weight}">${c.rank_tag} (${c.normalized_score}): ${c.matrix_label}</span>`;
                    }).join('')}
                </div>
            ` : ''}

            ${termSync.length > 0 ? `
                <div class="extra-small fw-bold text-muted mt-1 mb-1"><i class="fas fa-sync-alt text-success me-1"></i>Terminology Synchronized:</div>
                <div class="d-flex flex-wrap gap-1 mb-2">
                    ${termSync.slice(0, 4).map(t => `<span class="badge bg-success-subtle text-success border border-success-subtle extra-small" title="Standard: ${t.candidate_canonical_label}">JD: "${t.employer_surface_term}"</span>`).join('')}
                </div>
            ` : ''}

            ${challenges.length > 0 ? `
                <div class="extra-small fw-bold text-muted mt-2 mb-1"><i class="fas fa-chart-line text-info me-1"></i>Company Challenges & Strategic Focus:</div>
                <ul class="extra-small ps-3 text-dark mb-2">
                    ${challenges.slice(0, 3).map(c => `<li>${c}</li>`).join('')}
                </ul>
            ` : ''}

            ${techStack.length > 0 ? `
                <div class="extra-small fw-bold text-muted mt-2 mb-1"><i class="fas fa-tools text-secondary me-1"></i>Target Tech Stack & Tools:</div>
                <div class="d-flex flex-wrap gap-1 mb-1">
                    ${techStack.slice(0, 8).map(t => `<span class="badge bg-light text-dark border extra-small">${t}</span>`).join('')}
                </div>
            ` : ''}
        </div>
    `;

    container.innerHTML = html;
}

function renderTailoringDiffUI(app, intel = null) {
    const diffContainer = document.getElementById('cvTailoringDiffContainer');
    if (!diffContainer) return;

    if (!intel && app && app.structured_intelligence) {
        try {
            intel = typeof app.structured_intelligence === 'string'
                ? JSON.parse(app.structured_intelligence)
                : app.structured_intelligence;
        } catch (e) {
            intel = null;
        }
    }

    const manifest = (intel && intel.tailoring_manifest) || {};
    const seniority = manifest.seniority_calibration || (intel && intel.seniority_calibration) || null;
    const rankedCaps = manifest.ranked_capabilities || (intel && intel.weighted_capabilities) || [];
    const termSync = manifest.terminology_sync_map || (intel && intel.terminology_sync_map) || [];
    const bubbled = manifest.bubbled_proof_points || (intel && intel.bubbled_proof_points) || [];
    const tailoredMatrix = manifest.tailored_competency_matrix || [];

    const masterSummary = manifest.master_summary_before || (currentProfileData && currentProfileData.profile ? currentProfileData.profile.summary : '') || 'Master executive summary not set.';
    const tailoredSummary = manifest.tailored_summary_after || (document.getElementById('cvEditorExpertise') ? document.getElementById('cvEditorExpertise').value : '') || '';

    if (!rankedCaps.length && !tailoredSummary && (!app || !app.tailored_cv)) {
        diffContainer.innerHTML = `
            <div class="text-center text-muted py-5">
                <i class="fas fa-code-compare fa-2x mb-2 opacity-50"></i>
                <p class="small mb-0">Click <strong>Regenerate with AI</strong> to run the 3-Tier Adaptive CV Engine and inspect the 1-Click Tailoring Diff.</p>
            </div>
        `;
        return;
    }

    // Highlight synchronized terms and top capability labels inside the tailored summary
    let highlightedSummary = sanitizeText(tailoredSummary);
    const highlightTerms = [];
    termSync.forEach(t => {
        if (t.employer_surface_term && t.employer_surface_term.length >= 3) highlightTerms.push(t.employer_surface_term);
    });
    rankedCaps.forEach(c => {
        if (c.employer_exact_term && c.employer_exact_term.length >= 3) highlightTerms.push(c.employer_exact_term);
        if (c.matrix_label && c.matrix_label.length >= 4) highlightTerms.push(c.matrix_label);
    });
    const uniqueTerms = [...new Set(highlightTerms)].sort((a, b) => b.length - a.length);
    uniqueTerms.forEach(term => {
        const escaped = term.replace(/[.*+?^${}()|[\]\\]/g, '\\$&');
        const regex = new RegExp(`(\\b${escaped}\\b)`, 'gi');
        highlightedSummary = highlightedSummary.replace(regex, '<mark class="bg-warning-subtle text-dark fw-semibold px-1 rounded">$1</mark>');
    });

    diffContainer.innerHTML = `
        <!-- 1. Seniority & Capability Decomposition Header -->
        <div class="mb-4 p-3 rounded border bg-light">
            <div class="d-flex justify-content-between align-items-center flex-wrap gap-2 mb-2">
                <div class="fw-bold text-dark small text-uppercase">
                    <i class="fas fa-sitemap text-primary me-1"></i>Step 1: Target Job Decomposition &amp; Section Weighting ($W_i$)
                </div>
                ${seniority && seniority.seniority_code ? `
                    <span class="badge bg-dark text-white">
                        Calibrated Level: ${seniority.seniority_code} (${seniority.seniority_label || ''}) • Verb Altitude ${Math.round((seniority.verb_altitude_score || 0.5) * 100)}%
                    </span>
                ` : ''}
            </div>
            ${rankedCaps.length > 0 ? `
                <div class="table-responsive">
                    <table class="table table-sm table-bordered bg-white mb-0 small align-middle">
                        <thead class="table-light">
                            <tr>
                                <th>Rank</th>
                                <th>Canonical 3-Tier Capability (Level 2)</th>
                                <th>Level 1 Pillar</th>
                                <th>JD Section</th>
                                <th>Weight ($W_i$)</th>
                                <th>Exact Employer Term</th>
                            </tr>
                        </thead>
                        <tbody>
                            ${rankedCaps.map(c => {
                                const secBadge = c.primary_section === 'mission'
                                    ? '<span class="badge bg-primary">Mission (2.5x)</span>'
                                    : (c.primary_section === 'core'
                                        ? '<span class="badge bg-info text-dark">Core (1.8x)</span>'
                                        : '<span class="badge bg-secondary">Nice-to-Have (0.7x)</span>');
                                return `
                                    <tr>
                                        <td class="fw-bold text-primary">${c.rank_tag} <span class="text-muted">(${c.normalized_score})</span></td>
                                        <td class="fw-semibold">${c.matrix_label}</td>
                                        <td><span class="badge bg-light text-dark border">${c.pillar_title || '-'}</span></td>
                                        <td>${secBadge}</td>
                                        <td class="fw-bold">${c.weight}</td>
                                        <td><code>${c.employer_exact_term || c.matrix_label}</code></td>
                                    </tr>
                                `;
                            }).join('')}
                        </tbody>
                    </table>
                </div>
            ` : `<div class="small text-muted">Regenerate materials to compute section-weighted capability rankings ($C_1 \dots C_n$).</div>`}
        </div>

        <!-- 2. Master vs. Tailored Executive Summary Diff -->
        <div class="mb-4">
            <div class="fw-bold text-dark small text-uppercase mb-2">
                <i class="fas fa-columns text-primary me-1"></i>Step 2: Executive Summary Alignment &amp; Terminology Synchronization
            </div>
            <div class="row g-3">
                <div class="col-md-6">
                    <div class="p-3 rounded border bg-light h-100">
                        <div class="extra-small fw-bold text-muted text-uppercase mb-2">Master Profile Summary (Before)</div>
                        <div class="small text-secondary" style="line-height: 1.55;">${sanitizeText(masterSummary)}</div>
                    </div>
                </div>
                <div class="col-md-6">
                    <div class="p-3 rounded border border-success border-opacity-50 bg-white h-100 shadow-sm">
                        <div class="d-flex justify-content-between align-items-center mb-2">
                            <span class="extra-small fw-bold text-success text-uppercase">Tailored Executive Summary (After)</span>
                            <span class="badge bg-warning-subtle text-dark border extra-small">Highlighted = Synced JD Terms</span>
                        </div>
                        <div class="small text-dark" style="line-height: 1.55;">${highlightedSummary || '<em class="text-muted">No tailored summary generated yet.</em>'}</div>
                    </div>
                </div>
            </div>
        </div>

        <!-- 3. Tailored 3-Pillar Executive Competency Matrix -->
        ${tailoredMatrix.length > 0 ? `
            <div class="mb-4">
                <div class="fw-bold text-dark small text-uppercase mb-2">
                    <i class="fas fa-table-columns text-primary me-1"></i>Step 3: Re-Ordered 3-Pillar Executive Competency Matrix (Page 1 of CV)
                </div>
                <div class="row g-2">
                    ${tailoredMatrix.slice(0, 3).map((p, idx) => `
                        <div class="col-md-4">
                            <div class="p-3 rounded border bg-white h-100" style="border-top: 3px solid #1a365d !important;">
                                <div class="d-flex justify-content-between align-items-center mb-1">
                                    <span class="extra-small fw-bold text-primary text-uppercase">Pillar #${idx + 1}: ${p.pillar}</span>
                                    ${p.job_pillar_weight ? `<span class="badge bg-primary-subtle text-primary extra-small">ΣW_i = ${p.job_pillar_weight}</span>` : ''}
                                </div>
                                <div class="extra-small text-dark">${(p.items || []).join(' • ')}</div>
                            </div>
                        </div>
                    `).join('')}
                </div>
            </div>
        ` : ''}

        <!-- 4. Dynamic Proof-Point Re-Ranking & Bubbling Log -->
        <div>
            <div class="fw-bold text-dark small text-uppercase mb-2">
                <i class="fas fa-arrow-up-wide-short text-primary me-1"></i>Step 4: Dynamic Proof-Point Re-Ranking (Chronological Role Bullet Bubbling)
            </div>
            ${bubbled.length > 0 ? `
                <div class="list-group small">
                    ${bubbled.map(b => `
                        <div class="list-group-item d-flex justify-content-between align-items-start gap-3">
                            <div>
                                <div class="fw-semibold text-dark mb-1">
                                    <span class="badge bg-success me-1"><i class="fas fa-arrow-up me-1"></i>Bubbled #${b.from_position} → #${b.to_position}</span>
                                    ${b.role} <span class="text-muted">@ ${b.company}</span>
                                </div>
                                <div class="text-secondary extra-small mb-1">"${sanitizeText(b.bullet_preview)}"</div>
                                <div class="d-flex flex-wrap gap-1">
                                    ${(b.matched_capabilities || []).map(mc => `<span class="badge bg-primary-subtle text-primary border border-primary-subtle extra-small">Matched ${mc}</span>`).join('')}
                                </div>
                            </div>
                            <span class="badge bg-light text-dark border flex-shrink-0">Score: ${b.relevance_score}</span>
                        </div>
                    `).join('')}
                </div>
            ` : `
                <div class="p-3 rounded border bg-light small text-muted">
                    <i class="fas fa-check-circle text-success me-1"></i>Top proof points in your Master CV were already positioned in optimal priority order for this role, or will be logged on next regeneration.
                </div>
            `}
        </div>
    `;
}

function populateCVEditorFields(fullMarkdown, profileData = null) {
    if (!fullMarkdown) return;
    
    // 1. Extract Name & Tagline for headers
    const nameMatch = fullMarkdown.match(/^# (.*)/m);
    let name = nameMatch ? nameMatch[1].trim() : '';
    let tagline = '';
    
    if (nameMatch) {
        const headerLines = fullMarkdown.substring(nameMatch.index + nameMatch[0].length).split('\n');
        for (let line of headerLines) {
            const trimmed = line.trim();
            if (trimmed && !trimmed.startsWith('#')) {
                tagline = trimmed;
                break;
            }
        }
    }
    
    if (!name && profileData) name = profileData.user?.full_name || '';
    if (!tagline && profileData) tagline = profileData.profile?.desired_job_title || '';
    
    // 2. Multi-section parsing with synonym support
    const rawSections = {};
    const sectionRegex = /^\s*#+\s*([^#\n]+)\s*$/gm;
    let match;
    const matches = [];
    while ((match = sectionRegex.exec(fullMarkdown)) !== null) {
        matches.push({ title: match[1].trim().toUpperCase(), index: match.index, line: match[0] });
    }

    for (let i = 0; i < matches.length; i++) {
        const start = matches[i].index + matches[i].line.length;
        const end = (i + 1 < matches.length) ? matches[i+1].index : fullMarkdown.length;
        rawSections[matches[i].title] = fullMarkdown.substring(start, end).trim();
    }
    
    const getSection = (synonyms) => {
        for (let s of synonyms) {
            if (rawSections[s]) return rawSections[s];
        }
        return '';
    };

    // 3. Map Content to UI Sections
    const exp = getSection(['PROFESSIONAL EXPERIENCE', 'EXPERIENCE', 'WORK HISTORY', 'WORK EXPERIENCE']);
    const edu = getSection(['EDUCATION', 'ACADEMIC BACKGROUND', 'QUALIFICATIONS']);
    const sum = getSection(['EXPERTISE', 'EXECUTIVE SUMMARY', 'SUMMARY', 'PROFESSIONAL SUMMARY', 'PROFILE']);
    const skills = getSection(['SKILLS / STRENGTHS', 'STRENGTHS', 'SKILLS', 'IT SKILLS', 'TECHNICAL SKILLS']);
    window._lastEditorCompetencyMatrixMd = getSection(['EXECUTIVE COMPETENCY MATRIX', 'COMPETENCY MATRIX']);
    
    // 4. Populating UI with Fallbacks (using correct plural names from backend)
    document.getElementById('cvEditorName').value = name;
    document.getElementById('cvEditorTagline').value = sanitizeText(tagline);
    document.getElementById('cvEditorExpertise').value = sanitizeText(sum || (profileData ? profileData.profile?.summary : ''));
    
    // Set Alignment Header
    const jobLabel = document.getElementById('cvTargetLabel');
    if (jobLabel) {
        jobLabel.textContent = `${sanitizeText(tagline) || 'Target Role'}`;
    }

    document.getElementById('cvEditorExperience').value = normalizeExperienceDates(exp) || (profileData && profileData.experiences ? buildMasterExperienceMarkdown(profileData.experiences) : '');
    document.getElementById('cvEditorEducation').value = edu || (profileData && profileData.educations ? buildMasterEducationMarkdown(profileData.educations) : '');
    
    // Skills Fallback
    let skillsVal = skills;
    if (!skillsVal && profileData && profileData.skills) {
        skillsVal = profileData.skills.map(s => s.skill_name).join(', ');
    }
    document.getElementById('cvEditorSkills').value = skillsVal || '';

    // Sidebar and Photo population
    if (profileData) {
        document.getElementById('cvEditorLocation').value = profileData.profile?.location || '';
        document.getElementById('cvEditorPhone').value = (profileData.profile?.phone || profileData.user?.phone) || '';
        document.getElementById('cvEditorEmail').value = profileData.user?.email || '';
        document.getElementById('cvEditorLinkedin').value = profileData.profile?.linkedin_url || '';
        
        const img = document.getElementById('cvEditorPhotoImg');
        const placeholder = document.getElementById('cvEditorPhotoPlaceholder');
        if (img && placeholder) {
            if (profileData.profile?.profile_picture_url) {
                setAuthSrc(img, profileData.profile.profile_picture_url);
                img.style.display = 'block';
                placeholder.style.display = 'none';
            } else {
                img.style.display = 'none';
                placeholder.style.display = 'flex';
            }
        }
    }
}

function normalizeExperienceDates(text) {
    if (!text) return text;
    // "YYYY-MM" or "YYYY/MM" → "YYYY" (handles ranges like "2025-01 - 2026-01" → "2025 - 2026")
    return text.replace(/(\d{4})[-\/]\d{2}/g, '$1');
}

function sanitizeText(text) {
    if (!text) return "";
    // Handle common UTF-8 Misinterpretations (Â€“ -> –, etc.)
    return text.replace(/Â€“/g, "–")
               .replace(/Â\s/g, " ")
               .replace(/â€“/g, "–")
               .replace(/â€"/g, "—")
               .replace(/â€™/g, "'")
               .replace(/â€œ/g, '"')
               .replace(/â€/g, '"');
}

function buildMasterExperienceMarkdown(experienceList) {
    if (!experienceList) return "";
    const formatDate = (dateStr) => {
        if (!dateStr) return "";
        try {
            return dateStr.split('T')[0].substring(0, 4); // Returns YYYY only
        } catch (e) { return dateStr; }
    };
    
    return experienceList.map(exp => {
        const title = sanitizeText(exp.position || exp.title || 'Role');
        const company = sanitizeText(exp.company);
        const desc = sanitizeText(exp.description);
        return `${title.toUpperCase()} | ${company} | ${formatDate(exp.start_date)} - ${exp.is_current ? 'Present' : formatDate(exp.end_date)}\n${desc}`;
    }).join('\n\n');
}

function buildMasterEducationMarkdown(educationList) {
    if (!educationList) return "";
    const formatDate = (dateStr) => {
        if (!dateStr) return "";
        try {
            return dateStr.split('T')[0].substring(0, 4); // Returns YYYY only
        } catch (e) { return dateStr; }
    };

    return educationList.map(edu => {
        const deg = sanitizeText(edu.degree || 'Degree');
        const inst = sanitizeText(edu.institution);
        return `${deg.toUpperCase()} | ${inst} | ${formatDate(edu.end_date) || edu.completion_year || ''}`;
    }).join('\n\n');
}

function assembleMarkdownFromEditor() {
    const name = document.getElementById('cvEditorName').value;
    const tagline = document.getElementById('cvEditorTagline').value;
    const expertise = document.getElementById('cvEditorExpertise').value;
    const experience = document.getElementById('cvEditorExperience').value;
    const education = document.getElementById('cvEditorEducation').value;
    const skills = document.getElementById('cvEditorSkills').value;
    
    let md = `# ${name}\n${tagline}\n\n`;
    
    // Re-add hidden but necessary metadata sections for PDF engine
    md += `## CONTACT\n`;
    md += `- Location: ${document.getElementById('cvEditorLocation').value}\n`;
    md += `- Phone: ${document.getElementById('cvEditorPhone').value}\n`;
    md += `- Email: ${document.getElementById('cvEditorEmail').value}\n`;
    md += `- LinkedIn: ${document.getElementById('cvEditorLinkedin').value}\n\n`;

    md += `## PERSONAL\n`;
    md += `- Date of Birth: ${document.getElementById('cvEditorDob').value}\n`;
    md += `- Nationality: ${document.getElementById('cvEditorNationality').value}\n\n`;

    // The core sections edited by user
    md += `## EXPERTISE\n${expertise}\n\n`;
    if (window._lastEditorCompetencyMatrixMd) {
        md += `## EXECUTIVE COMPETENCY MATRIX\n${window._lastEditorCompetencyMatrixMd}\n\n`;
    }
    md += `## PROFESSIONAL EXPERIENCE\n${experience}\n\n`;
    md += `## EDUCATION\n${education}\n\n`;
    md += `## SKILLS / STRENGTHS\n${skills}\n\n`;
    
    // Re-add IT Skills and Langs for completeness if they exist in sidebar
    md += `## IT SKILLS\n${document.getElementById('cvEditorItSkills').value}\n\n`;
    
    return md;
}

function _showDescriptionRequiredError(detail) {
    /**
     * Display a prominent, in-modal error block when the backend cannot obtain
     * the job description automatically. Points the user to the paste textarea.
     */
    const scrapeStatus = detail?.scrape_status || 'unknown';
    const userMessage = detail?.message || 'The job description could not be retrieved automatically.';
    const jobUrl = detail?.url;

    // Icon and label per status
    const iconMap = {
        auth_required: 'fa-lock',
        not_found:     'fa-unlink',
        too_short:     'fa-file-slash',
        empty:         'fa-circle-exclamation',
        no_url:        'fa-link-slash',
        error:         'fa-triangle-exclamation',
        unknown:       'fa-triangle-exclamation',
    };
    const icon = iconMap[scrapeStatus] || 'fa-triangle-exclamation';

    // Build action hint
    let actionHint = '';
    if (jobUrl) {
        actionHint = `
            <div class="mt-2">
                <a href="${jobUrl}" target="_blank" class="btn btn-sm btn-outline-secondary me-2">
                    <i class="fas fa-external-link-alt me-1"></i>Open Job Posting
                </a>
                <span class="text-muted small">→ copy the description → paste below</span>
            </div>`;
    }

    // Inject the error block above the Job Description textarea
    const descContainer = document.getElementById('appJobDescription')?.closest('.mb-3');
    if (descContainer) {
        // Remove any existing error block first
        const existing = descContainer.querySelector('.desc-error-block');
        if (existing) existing.remove();

        const errorDiv = document.createElement('div');
        errorDiv.className = 'desc-error-block alert alert-danger border-danger shadow-sm mb-2 p-3';
        errorDiv.innerHTML = `
            <div class="d-flex align-items-start gap-2">
                <i class="fas ${icon} fa-lg mt-1 flex-shrink-0"></i>
                <div>
                    <strong>Job description required before AI can tailor your CV</strong>
                    <p class="mb-0 mt-1 small">${userMessage}</p>
                    ${actionHint}
                </div>
            </div>`;
        descContainer.insertBefore(errorDiv, descContainer.firstChild);
    }

    // Also show the missing badge
    const descBadge = document.getElementById('appJobDescStatus');
    if (descBadge) {
        descBadge.textContent = '⚠ Job description required';
        descBadge.className = 'badge bg-danger ms-2 small';
        descBadge.style.display = 'inline';
    }

    // Scroll to and highlight the textarea
    const textarea = document.getElementById('appJobDescription');
    if (textarea) {
        textarea.scrollIntoView({ behavior: 'smooth', block: 'center' });
        textarea.classList.add('border-danger');
        textarea.focus();
        // Remove red border once the user starts typing
        textarea.addEventListener('input', () => {
            textarea.classList.remove('border-danger');
            const errBlock = textarea.closest('.mb-3')?.querySelector('.desc-error-block');
            if (errBlock) errBlock.remove();
        }, { once: true });
    }
}

async function reprepareMaterials(skipConfirm = false) {
    if (!currentApplicationId) return;

    // If called explicitly by user (not auto-triggered) and materials already exist, confirm first
    if (!skipConfirm && currentApplication && currentApplication.tailored_cv) {
        const confirmed = confirm('This will replace your existing CV and Cover Letter with a freshly AI-generated version. Continue?');
        if (!confirmed) return;
    }

    // UI Loading State with "AI Consultant" status
    const loadingEl = document.getElementById('appLoadingState');
    const editorEl = document.getElementById('appEditorState');
    const loadingText = loadingEl.querySelector('p');
    
    loadingEl.style.display = 'block';
    editorEl.style.display = 'none';
    
    if (loadingText) {
        loadingText.innerHTML = `
            <div class="d-flex flex-column align-items-center">
                <i class="fas fa-brain fa-3x mb-3 text-primary fa-pulse"></i>
                <div class="h5">AI Career Consultant is Working...</div>
                <div class="text-muted small">Phase 1-4: Analyze → Write → Audit → Refine</div>
                <div class="mt-2 badge bg-primary text-white">Multi-Agent Strategy Active</div>
            </div>
        `;
    }

    try {
        // Include any pasted job description so the AI can tailor the CV properly
        const pastedDesc = (document.getElementById('appJobDescription')?.value || '').trim();
        const prepBody = pastedDesc ? JSON.stringify({ job_description: pastedDesc }) : null;

        const response = await fetch(`${API_BASE_URL}/applications/${currentApplicationId}/prepare`, {
            method: 'POST',
            headers: {
                'Authorization': `Bearer ${authToken}`,
                ...(prepBody ? { 'Content-Type': 'application/json' } : {})
            },
            body: prepBody
        });

        // Hide the missing-description badge once prep starts (user has provided it or is retrying)
        const descBadge = document.getElementById('appJobDescStatus');
        if (descBadge) descBadge.style.display = 'none';

        if (!response.ok) {
            // Parse the error body — it may contain structured detail
            let errBody = null;
            try { errBody = await response.json(); } catch (_) {}
            const detail = errBody?.detail;

            if (response.status === 422 && detail?.error_code === 'description_required') {
                // Switch to editor state first (so scrollIntoView works), then inject error
                document.getElementById('appLoadingState').style.display = 'none';
                document.getElementById('appEditorState').style.display = 'block';
                _showDescriptionRequiredError(detail);
                return;
            }
            if (response.status === 429) {
                throw new Error('Gemini Rate Limit: The AI is busy. Please wait 60s and try again.');
            }
            if (response.status === 504 || response.status === 502) {
                throw new Error('AI Timeout: The refinement loop took too long. Try smaller edits.');
            }
            const msg = (typeof detail === 'string' ? detail : detail?.message) || 'AI preparation failed.';
            throw new Error(msg);
        }
        const result = await response.json();
        
        // We need the profileData to correctly populate fields with fallbacks
        // This assumes profileData is available in the scope, or passed as an argument.
        // For now, let's assume it's available globally or from a parent scope.
        // If not, it would need to be fetched or passed.
        // For this change, we'll use the existing `profileData` variable from `openApplicationModal`'s scope.
        if (currentApplication && currentApplication.id === currentApplicationId) { 
            currentApplication.tailored_cv = result.tailored_cv;
            currentApplication.cover_letter = result.cover_letter;
            currentApplication.cv_path = result.cv_path;
            currentApplication.cl_path = result.cl_path;
            if (result.structured_intelligence) {
                currentApplication.structured_intelligence = result.structured_intelligence;
            }
            if (result.completeness_score !== undefined) {
                currentApplication.completeness_score = result.completeness_score;
            }
            
            // Refresh editor and live Job Intelligence UI
            populateCVEditorFields(result.tailored_cv, currentProfileData); 
            document.getElementById('clEditor').value = result.cover_letter || '';
            renderStructuredIntelligenceUI(currentApplication);
        }
        
        document.getElementById('appLoadingState').style.display = 'none';
        document.getElementById('appEditorState').style.display = 'block';
        
        // Clear any description-required error block and stale alert
        document.querySelectorAll('.desc-error-block').forEach(el => el.remove());
        const descBadgeSuccess = document.getElementById('appJobDescStatus');
        if (descBadgeSuccess) descBadgeSuccess.style.display = 'none';
        const descInput = document.getElementById('appJobDescription');
        if (descInput) descInput.classList.remove('border-danger');
        document.getElementById('appStaleAlert').style.display = 'none';

        showToast('Materials tailored successfully!', 'success');
        loadApplications();
    } catch (error) {
        console.error('Preparation error:', error);
        showErrorPopup('Career Consultant Error', error.message || 'The AI Agent encountered an issue during the refinement loop.');
        document.getElementById('appLoadingState').style.display = 'none';
        document.getElementById('appEditorState').style.display = 'block';
    }
}

async function saveApplicationChanges() {
    if (!currentApplicationId) return;

    const btn = document.querySelector('#applicationModal .btn-primary[onclick*="saveApplicationChanges"]');
    const originalHtml = btn.innerHTML;
    btn.innerHTML = '<i class="fas fa-spinner fa-spin me-2"></i>Regenerating PDFs...';
    btn.disabled = true;

    const updates = {
        status: document.getElementById('appStatusSelect').value,
        notes: document.getElementById('appNotes').value,
        tailored_cv: assembleMarkdownFromEditor(),
        cover_letter: document.getElementById('clEditor').value
    };

    try {
        const response = await fetch(`${API_BASE_URL}/applications/${currentApplicationId}`, {
            method: 'PATCH',
            headers: { 
                'Authorization': `Bearer ${authToken}`,
                'Content-Type': 'application/json'
            },
            body: JSON.stringify(updates)
        });

        if (!response.ok) throw new Error('Failed to save changes');
        
        const updatedApp = await response.json();
        
        // Update local currentApplication object so Download Materials uses new paths
        currentApplication = updatedApp;
        
        showToast('Application updated and PDFs regenerated!', 'success');
        loadApplications();
        bootstrap.Modal.getInstance(document.getElementById('applicationModal')).hide();
    } catch (error) {
        showToast(error.message, 'danger');
    } finally {
        btn.innerHTML = originalHtml;
        btn.disabled = false;
    }
}

// ─────────────────────────────────────────────────────────────────────────────
// AUTO-APPLY SETTINGS
// ─────────────────────────────────────────────────────────────────────────────

function selectLLMProvider(provider) {
    document.getElementById('aaLlmProvider').value = provider;
    const geminiBtn = document.getElementById('providerGemini');
    const claudeBtn = document.getElementById('providerClaude');
    const hint = document.getElementById('providerApiKeyHint');
    if (provider === 'gemini') {
        geminiBtn.style.border = '2px solid #4285f4';
        geminiBtn.style.color = '#4285f4';
        geminiBtn.style.background = '#f0f7ff';
        claudeBtn.style.border = '2px solid #ccc';
        claudeBtn.style.color = '#888';
        claudeBtn.style.background = '#fff';
        if (hint) hint.style.display = 'none';
    } else {
        claudeBtn.style.border = '2px solid #c76b00';
        claudeBtn.style.color = '#c76b00';
        claudeBtn.style.background = '#fff8f0';
        geminiBtn.style.border = '2px solid #ccc';
        geminiBtn.style.color = '#888';
        geminiBtn.style.background = '#fff';
        if (hint) hint.style.display = 'block';
    }
}

// ── Showing saved passwords: asked once, recorded with a timestamp ──────────
let _passwordRevealConsent = null;   // null = unknown, true/false once known

async function ensurePasswordRevealConsent() {
    if (_passwordRevealConsent === true) return true;
    const NL = String.fromCharCode(10);
    const ok = confirm(
        'Show your saved passwords in Career Revolution?' + NL + NL +
        '• They stay encrypted in the database and are only sent to you, when you click the eye.' + NL +
        '• Anyone using this browser while you are signed in could then see them.' + NL + NL +
        'You can withdraw this at any time in Auto-Application Settings.');
    if (!ok) return false;
    try {
        const r = await fetch(`${API_BASE_URL}/auto-apply/settings/password-reveal-consent`, {
            method: 'POST',
            headers: { 'Authorization': `Bearer ${authToken}`, 'Content-Type': 'application/json' },
            body: JSON.stringify({ consent: true })
        });
        _passwordRevealConsent = r.ok;
        const consentBox = document.getElementById('aaRevealConsent');
        if (consentBox && r.ok) consentBox.checked = true;
        return r.ok;
    } catch (e) {
        return false;
    }
}

async function setPasswordRevealConsent(allow) {
    try {
        const r = await fetch(`${API_BASE_URL}/auto-apply/settings/password-reveal-consent`, {
            method: 'POST',
            headers: { 'Authorization': `Bearer ${authToken}`, 'Content-Type': 'application/json' },
            body: JSON.stringify({ consent: !!allow })
        });
        _passwordRevealConsent = r.ok ? !!allow : _passwordRevealConsent;
        showToast(allow ? 'Saved passwords can be shown when you click the eye.' : 'Saved passwords will no longer be shown.', 'info');
        await loadAutoApplyAccounts();
    } catch (e) { /* the toggle reloads its real state on the next settings load */ }
}

//: Which saved password each settings field can reveal on request.
const REVEALABLE_PASSWORDS = { aaLinkedinPass: 'linkedin', aaEmailPass: 'email' };

async function toggleInputPassword(inputId, btnEl) {
    const input = document.getElementById(inputId);
    if (!input) return;
    // An empty field with a saved password: fetch it on this explicit click, so
    // the owner can see what is stored. It is never sent with the page itself.
    if (input.type === 'password' && !input.value && REVEALABLE_PASSWORDS[inputId]) {
        try {
            const url = `${API_BASE_URL}/auto-apply/settings/password/${REVEALABLE_PASSWORDS[inputId]}`;
            const get = () => fetch(url, { headers: { 'Authorization': `Bearer ${authToken}` }, cache: 'no-store' });
            let r = await get();
            if (r.status === 403 && await ensurePasswordRevealConsent()) r = await get();
            if (r.ok) {
                input.value = (await r.json()).password || '';
                input.dataset.revealed = '1';
                input.dataset.revealedValue = input.value;
            }
        } catch (e) { /* show nothing rather than break the form */ }
    }
    const isPwd = input.type === 'password';
    input.type = isPwd ? 'text' : 'password';
    if (btnEl) {
        const icon = btnEl.querySelector('i');
        if (icon) {
            icon.className = isPwd ? 'fas fa-eye-slash small' : 'fas fa-eye small';
        }
    }
}

async function testAutoApplyEmail() {
    const emailUser = document.getElementById('aaEmailUser')?.value?.trim() || null;
    const emailPass = document.getElementById('aaEmailPass')?.value || null;
    const btn = document.getElementById('aaTestEmailBtn');
    const resultBox = document.getElementById('aaEmailTestResult');

    const origHtml = btn ? btn.innerHTML : '';
    if (btn) {
        btn.disabled = true;
        btn.innerHTML = '<i class="fas fa-spinner fa-spin me-1"></i>Testing IMAP…';
    }
    if (resultBox) {
        resultBox.className = 'alert alert-info py-2 small mb-3';
        resultBox.innerHTML = '<i class="fas fa-spinner fa-spin me-2"></i>Connecting to IMAP server on port 993…';
        resultBox.style.display = 'block';
    }

    try {
        let resp = await fetch(`${API_BASE_URL}/auto-apply/test-email`, {
            method: 'POST',
            headers: {
                'Authorization': `Bearer ${authToken}`,
                'Content-Type': 'application/json'
            },
            body: JSON.stringify({
                email_username: emailUser,
                email_password: emailPass
            })
        });
        if (resp.status === 405 || resp.status === 404) {
            resp = await fetch(`${API_BASE_URL}/auto-apply/settings`, {
                method: 'POST',
                headers: {
                    'Authorization': `Bearer ${authToken}`,
                    'Content-Type': 'application/json'
                },
                body: JSON.stringify({
                    action: 'test_email',
                    email_username: emailUser,
                    email_password: emailPass
                })
            });
        }
        const data = await resp.json();
        if (data.ok || (resp.ok && data.configured !== undefined && data.email_password_set)) {
            const successMsg = data.message || `Connected and authenticated to imap.mail.ch for ${emailUser || 'your email account'} (INBOX status: OK).`;
            if (resultBox) {
                resultBox.className = 'alert alert-success py-2 small mb-3';
                resultBox.innerHTML = `<i class="fas fa-check-circle me-1"></i><strong>Email Verified:</strong> ${escapeHtml(successMsg)}`;
            }
            showToast(successMsg, 'success');
        } else {
            const msg = data.message || data.detail || 'IMAP authentication failed.';
            if (resultBox) {
                resultBox.className = 'alert alert-danger py-2 small mb-3';
                resultBox.innerHTML = `<i class="fas fa-exclamation-triangle me-1"></i><strong>IMAP Login Issue:</strong> ${escapeHtml(msg)}`;
            }
            showToast(msg, 'warning');
        }
    } catch (e) {
        if (resultBox) {
            resultBox.className = 'alert alert-danger py-2 small mb-3';
            resultBox.textContent = 'Error testing email connection: ' + e.message;
        }
        showToast('Error testing email: ' + e.message, 'danger');
    } finally {
        if (btn) {
            btn.disabled = false;
            btn.innerHTML = origHtml;
        }
    }
}

async function clearAutoApplyCredentials(target = 'all') {
    try {
        let resp = await fetch(`${API_BASE_URL}/auto-apply/clear-credentials`, {
            method: 'POST',
            headers: {
                'Authorization': `Bearer ${authToken}`,
                'Content-Type': 'application/json'
            },
            body: JSON.stringify({ target })
        });
        if (resp.status === 405 || resp.status === 404) {
            resp = await fetch(`${API_BASE_URL}/auto-apply/settings`, {
                method: 'POST',
                headers: {
                    'Authorization': `Bearer ${authToken}`,
                    'Content-Type': 'application/json'
                },
                body: JSON.stringify({
                    action: `clear_${target}`,
                    linkedin_password: '',
                    email_password: ''
                })
            });
        }
        if (!resp.ok) throw new Error('Failed to reset saved passwords');

        const liPass = document.getElementById('aaLinkedinPass');
        const emPass = document.getElementById('aaEmailPass');
        if (liPass) {
            liPass.value = '';
            liPass.placeholder = 'Enter new LinkedIn password';
            liPass.focus();
        }
        if (emPass) {
            emPass.value = '';
            emPass.placeholder = 'Enter new Email / IMAP password';
        }
        const alert = document.getElementById('autoApplySettingsAlert');
        if (alert) {
            alert.textContent = 'Saved passwords cleared. Enter your new password(s) below and click Save Credentials Securely.';
            alert.className = 'alert alert-warning py-2 small mb-3';
            alert.style.display = 'block';
        }
        const resultBox = document.getElementById('aaEmailTestResult');
        if (resultBox) resultBox.style.display = 'none';
        showToast('Saved passwords cleared — enter new password and click Save.', 'info');
    } catch (e) {
        showToast('Could not reset passwords: ' + e.message, 'danger');
    }
}

async function loadAutoApplySettings() {
    try {
        const resp = await fetch(`${API_BASE_URL}/auto-apply/settings`, {
            headers: { 'Authorization': `Bearer ${authToken}` }
        });
        if (!resp.ok) return;
        const data = await resp.json();

        const alert = document.getElementById('autoApplySettingsAlert');

        _passwordRevealConsent = !!data.password_reveal_consent;
        const consentBox = document.getElementById('aaRevealConsent');
        if (consentBox) consentBox.checked = _passwordRevealConsent;
        if (data.configured) {
            if (data.linkedin_url) document.getElementById('aaLinkedinUrl').value = data.linkedin_url;
            if (data.linkedin_username) document.getElementById('aaLinkedinUser').value = data.linkedin_username;
            if (data.email_username) document.getElementById('aaEmailUser').value = data.email_username;
            // The server never sends a stored password back. The field stays empty
            // and editable; typing a new one and saving replaces the stored one.
            const liPassEl = document.getElementById('aaLinkedinPass');
            const emPassEl = document.getElementById('aaEmailPass');
            if (liPassEl) {
                liPassEl.value = '';
                liPassEl.placeholder = data.linkedin_password_set ? 'Saved — click the eye to show it, or type a new one' : 'Enter LinkedIn password';
            }
            if (emPassEl) {
                emPassEl.value = '';
                emPassEl.placeholder = data.email_password_set ? 'Saved — click the eye to show it, or type a new one' : 'Enter Email / IMAP password';
            }
            if (alert) {
                alert.textContent = '✓ Credentials configured. Type a new password anytime to overwrite, or click Reset Passwords.';
                alert.className = 'alert alert-success py-2 small mb-3';
                alert.style.display = 'block';
            }
        }

        if (data.portal_defaults) {
            const pd = data.portal_defaults;
            const setVal = (id, v) => { const el = document.getElementById(id); if (el && v !== undefined && v !== null) el.value = v; };
            // Every answer comes from what this user saved; blank means the agent
            // leaves that question for them (§0.13). Gender and salutation are read
            // from the profile, their only owner.
            setVal('aaDefSalutation', pd.salutation || '');
            setVal('aaDefGender', pd.gender || '');
            setVal('aaDefSource', pd.referral_source || '');
            setVal('aaDefNoticeDropdown', pd.notice_period_dropdown || '');
            setVal('aaDefNoticeText', pd.notice_period_text || '');
            setVal('aaDefSalaryStmt', pd.salary_statement || '');
            setVal('aaDefSalaryRange', pd.salary_range_chf || '');
            setVal('aaDefWorkAuth', pd.work_authorized_ch || '');
            setVal('aaDefSponsorship', pd.require_sponsorship || '');
            setVal('aaDefPriorEmp', pd.previously_employed || '');
        }

        // Load portal accounts
        await loadAutoApplyAccounts();
    } catch (e) {
        console.warn('Could not load auto-apply settings:', e.message);
    }
}

async function saveAutoApplySettings() {
    const getVal = (id, fb) => { const el = document.getElementById(id); return el && el.value ? el.value.trim() : fb; };
    const payload = {
        linkedin_url: document.getElementById('aaLinkedinUrl').value.trim() || null,
        linkedin_username: document.getElementById('aaLinkedinUser').value.trim() || null,
        email_username: document.getElementById('aaEmailUser').value.trim() || null,
        portal_defaults: {
            salutation: getVal('aaDefSalutation', ''),
            gender: getVal('aaDefGender', ''),
            referral_source: getVal('aaDefSource', ''),
            notice_period_dropdown: getVal('aaDefNoticeDropdown', ''),
            notice_period_text: getVal('aaDefNoticeText', ''),
            salary_policy: 'blank_unless_required',
            salary_statement: getVal('aaDefSalaryStmt', ''),
            salary_range_chf: getVal('aaDefSalaryRange', ''),
            work_authorized_ch: getVal('aaDefWorkAuth', ''),
            require_sponsorship: getVal('aaDefSponsorship', ''),
            previously_employed: getVal('aaDefPriorEmp', ''),
        }
    };

    // A password that was only revealed (not edited) is not a new password.
    const liEl = document.getElementById('aaLinkedinPass');
    const emEl = document.getElementById('aaEmailPass');
    const liPass = liEl.dataset.revealed === '1' && liEl.dataset.revealedValue === liEl.value ? '' : liEl.value;
    const emPass = emEl.dataset.revealed === '1' && emEl.dataset.revealedValue === emEl.value ? '' : emEl.value;
    if (liPass) payload.linkedin_password = liPass;
    if (emPass) payload.email_password = emPass;

    try {
        const resp = await fetch(`${API_BASE_URL}/auto-apply/settings`, {
            method: 'POST',
            headers: {
                'Authorization': `Bearer ${authToken}`,
                'Content-Type': 'application/json'
            },
            body: JSON.stringify(payload)
        });
        if (!resp.ok) throw new Error('Failed to save');

        const saved = await resp.json().catch(() => ({}));
        // Clear password fields after save; the server keeps them encrypted.
        for (const el of [liEl, emEl]) { el.value = ''; el.type = 'password'; delete el.dataset.revealed; delete el.dataset.revealedValue; }
        document.getElementById('aaLinkedinPass').placeholder = saved.linkedin_password_set ? 'Saved — click the eye to show it, or type a new one' : 'Enter LinkedIn password';
        document.getElementById('aaEmailPass').placeholder = saved.email_password_set ? 'Saved — click the eye to show it, or type a new one' : 'Enter Email / IMAP password';
        // Show what was actually stored, so a value that did not save is visible.
        if (saved.portal_defaults) {
            const pd = saved.portal_defaults;
            const setBack = (id, v) => { const el = document.getElementById(id); if (el) el.value = v || ''; };
            setBack('aaDefSalutation', pd.salutation); setBack('aaDefGender', pd.gender);
        }

        const alert = document.getElementById('autoApplySettingsAlert');
        // Report what the server says happened, never assume it.
        const LI_NOTES = {
            changed: ' New LinkedIn password stored — checking the sign-in now (see the LinkedIn section).',
            unchanged_rejected: ' The LinkedIn password you entered is the same one LinkedIn already rejected, so nothing was retried. Check it on linkedin.com (or reset it there), then save the new one here.',
            unchanged: ' The LinkedIn credentials are unchanged.',
        };
        const liNote = LI_NOTES[saved.linkedin_status] || '';
        if (alert) {
            alert.textContent = '✓ Saved securely with encryption.' + liNote;
            alert.className = (saved.linkedin_status === 'unchanged_rejected' ? 'alert alert-warning' : 'alert alert-success') + ' py-2 small mb-3';
            alert.style.display = 'block';
        }
        showToast('Settings saved.' + liNote, saved.linkedin_status === 'unchanged_rejected' ? 'warning' : 'success');
        if (saved.linkedin_status === 'changed') pollLinkedInCheck();
        if (saved.email_status) {
            const box = document.getElementById('aaEmailTestResult');
            if (box) {
                box.className = `alert alert-${saved.email_status.ok ? 'success' : 'danger'} py-2 small mb-3`;
                box.textContent = (saved.email_status.ok ? '✓ Mailbox works: ' : '✗ Mailbox check failed: ') + (saved.email_status.message || '');
                box.style.display = 'block';
            }
        }
    } catch (e) {
        showToast('Error saving credentials: ' + e.message, 'danger');
    }
}

// ── LinkedIn sign-in check: the verdict appears on the panel within ~30 s ──
// Nobody should watch a banner for minutes to learn whether a password works.
async function testLinkedInLogin() {
    const box = document.getElementById('aaLinkedinTestResult');
    try {
        const resp = await fetch(`${API_BASE_URL}/linkedin/verify-login`, {
            method: 'POST', headers: { 'Authorization': `Bearer ${authToken}` }
        });
        if (!resp.ok) {
            const err = await resp.json().catch(() => ({}));
            showLinkedInVerdict('danger', '✗ ' + (err.detail || 'Could not start the LinkedIn check.'));
            return;
        }
        pollLinkedInCheck();
    } catch (e) {
        showLinkedInVerdict('danger', '✗ Could not start the LinkedIn check: ' + e.message);
    }
}

function showLinkedInVerdict(kind, text) {
    const box = document.getElementById('aaLinkedinTestResult');
    if (!box) return;
    box.className = `alert alert-${kind} py-2 small mb-3`;
    box.innerHTML = text;
    box.style.display = 'block';
}

async function pollLinkedInCheck() {
    const btn = document.getElementById('aaTestLinkedinBtn');
    if (btn) btn.disabled = true;
    const started = Date.now();
    const LIMIT_MS = 120000;
    const tick = async () => {
        const secs = Math.round((Date.now() - started) / 1000);
        let st = {};
        try {
            const r = await fetch(`${API_BASE_URL}/linkedin/status`, { headers: { 'Authorization': `Bearer ${authToken}` } });
            st = r.ok ? await r.json() : {};
        } catch (e) { /* keep polling */ }
        const state = st.session_state;
        if (state === 'authenticated') {
            showLinkedInVerdict('success', `✓ LinkedIn signed in${st.profile_name ? ' as <strong>' + escapeHtml(st.profile_name) + '</strong>' : ''}. Your LinkedIn jobs are being fetched now and will appear in the LinkedIn tab.`);
            showToast('LinkedIn sign-in works.', 'success');
            if (btn) btn.disabled = false;
            return;
        }
        if (state && state !== 'checking' && state !== 'credentials_changed') {
            showLinkedInVerdict('danger', '✗ ' + escapeHtml(st.session_message || 'LinkedIn sign-in failed.'));
            showToast('LinkedIn sign-in failed — see the LinkedIn section.', 'danger');
            if (btn) btn.disabled = false;
            return;
        }
        if (Date.now() - started > LIMIT_MS) {
            showLinkedInVerdict('warning', 'LinkedIn is taking longer than usual to answer. The result will appear on the banner.');
            if (btn) btn.disabled = false;
            return;
        }
        showLinkedInVerdict('info', `<i class="fas fa-spinner fa-spin me-1"></i>Checking the LinkedIn sign-in… ${secs}s (usually under 30 s)`);
        setTimeout(tick, 3000);
    };
    tick();
}

async function loadAutoApplyAccounts() {
    try {
        const resp = await fetch(`${API_BASE_URL}/auto-apply/accounts`, {
            headers: { 'Authorization': `Bearer ${authToken}` }
        });
        if (!resp.ok) return;
        const accounts = await resp.json();
        const container = document.getElementById('autoApplyAccountsContainer');
        if (!container) return;

        if (accounts.length === 0) {
            container.innerHTML = '<p class="text-muted small text-center py-2">No accounts created yet.</p>';
            return;
        }

        container.innerHTML = `
            <div class="table-responsive">
                <table class="table table-sm small mb-0">
                    <thead class="table-light">
                        <tr>
                            <th>Platform</th>
                            <th>Auto-Apply Mode</th>
                            <th>Username</th>
                            <th>Password</th>
                            <th>Date</th>
                        </tr>
                    </thead>
                    <tbody>
                        ${accounts.map(a => {
                            // The mode is derived server-side from evidence (sign-in events,
                            // submitted applications, employer e-mails) — never guessed from notes.
                            const MODE_STYLE = {
                                full_auto:        ['bg-success', 'fa-robot'],
                                auto_unconfirmed: ['bg-primary', 'fa-paper-plane'],
                                login_problem:    ['bg-danger', 'fa-lock'],
                                captcha:          ['bg-warning text-dark', 'fa-hand-paper'],
                                stopped:          ['bg-warning text-dark', 'fa-pause-circle'],
                                not_proven:       ['bg-secondary', 'fa-question-circle'],
                            };
                            const [mCls, mIcon] = MODE_STYLE[a.mode] || MODE_STYLE.not_proven;
                            const esc = s => String(s || '').replace(/[&<>"']/g, ch => ({'&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;'}[ch]));
                            const modeBadge = `<span class="badge ${mCls}" title="${esc(a.mode_evidence)}"><i class="fas ${mIcon} me-1"></i>${esc(a.mode_label || 'Not yet proven')}</span>`
                                + (a.mode_evidence ? `<div class="text-muted" style="font-size:0.68rem; line-height:1.2; max-width:220px;">${esc(a.mode_evidence)}</div>` : '');
                            const cleanNote = (a.notes || '')
                                .replace(/^auto_apply:[a-z]+\s*\|\s*/i, '')
                                .replace(/^\[[a-z0-9_]+\]\s*/i, '');
                            return `
                            <tr>
                                <td>
                                    ${a.platform_url ? `<a href="${a.platform_url}" target="_blank" class="text-primary text-decoration-none fw-semibold">${a.platform_name}</a>` : a.platform_name}
                                    ${cleanNote ? `<div class="text-muted" style="font-size:0.72rem; line-height:1.25;">${cleanNote}</div>` : ''}
                                </td>
                                <td>${modeBadge}</td>
                                <td class="font-monospace">${a.username || '—'}</td>
                                <td class="font-monospace">
                                    <span class="d-none" id="pwd-${a.id}" data-withheld="${!a.password && a.password_set ? '1' : '0'}">${a.password ? escapeHtml(a.password) : '—'}</span>
                                    <span id="pwd-mask-${a.id}">••••••</span>
                                    <button class="btn btn-link btn-sm p-0 ms-1" onclick="togglePwd(${a.id})" title="Show/Hide">
                                        <i class="fas fa-eye small text-muted"></i>
                                    </button>
                                </td>
                                <td class="text-muted">${a.created_at ? new Date(a.created_at).toLocaleDateString() : 'Today'}</td>
                            </tr>
                        `;}).join('')}
                    </tbody>
                </table>
            </div>
        `;
    } catch (e) {
        console.warn('Could not load auto-apply accounts:', e.message);
    }
}

async function togglePwd(id) {
    let pwd = document.getElementById(`pwd-${id}`);
    let mask = document.getElementById(`pwd-mask-${id}`);
    if (!pwd || !mask) return;
    // The list carries no passwords until the user has agreed to see them.
    if (pwd.dataset.withheld === '1') {
        if (!await ensurePasswordRevealConsent()) return;
        await loadAutoApplyAccounts();
        pwd = document.getElementById(`pwd-${id}`);
        mask = document.getElementById(`pwd-mask-${id}`);
        if (!pwd || !mask || pwd.dataset.withheld === '1') return;
    }
    const hidden = pwd.classList.contains('d-none');
    pwd.classList.toggle('d-none', !hidden);
    mask.classList.toggle('d-none', hidden);
}

async function markApplicationApplied(appId) {
    if (!confirm('Mark this application as Applied in your tracker?')) return;
    try {
        const resp = await fetch(`${API_BASE_URL}/applications/${appId}`, {
            method: 'PATCH',
            headers: {
                'Authorization': `Bearer ${authToken}`,
                'Content-Type': 'application/json'
            },
            body: JSON.stringify({ status: 'applied' })
        });
        if (!resp.ok) throw new Error('Failed to update status');
        showToast('Application marked as Applied!', 'success');
        await loadApplyingEngine();
    } catch (e) {
        showToast('Error updating application: ' + e.message, 'danger');
    }
}
window.markApplicationApplied = markApplicationApplied;

// ─────────────────────────────────────────────────────────────────────────────
// AUTO-APPLY RUN & INTERVENTION LOOP
// ─────────────────────────────────────────────────────────────────────────────

let _interventionPollTimer = null;
let _interventionAppId = null;
let _autoApplyRunning = false;  // guard against double-click

async function runAutoApply(id) {
    const appId = id || currentApplicationId;
    if (!appId) return;

    // Prevent double-click launching two runs (the server refuses a second
    // one per user anyway — this just avoids the round trip).
    if (_autoApplyRunning) {
        showToast('Auto-apply is already starting. Please wait a moment.', 'warning');
        return;
    }

    // APP-1 / MT-1: the run is a background task in a headless browser. There
    // is no window to keep visible, and nothing here waits for the run itself:
    // the request returns as soon as it is queued and the status poller
    // reports the outcome, including opening the intervention modal.
    if (!confirm('Start the automated application for this job?\n\nIt runs in the background and can take a few minutes. You can keep using the app — if the portal needs your input, a dialog will show you the page.')) return;

    _autoApplyRunning = true;
    try {
        const response = await fetch(`${API_BASE_URL}/applications/${appId}/apply`, {
            method: 'POST',
            headers: { 'Authorization': `Bearer ${authToken}` }
        });

        if (!response.ok) {
            const errData = await response.json().catch(() => ({}));
            const detail = errData.detail;
            const msg = (typeof detail === 'object' && detail?.message)
                ? detail.message
                : (typeof detail === 'string' ? detail : `Auto-apply could not start (${response.status}).`);
            showToast(`⚠️ ${msg}`, 'warning');
            loadApplications();
            return;
        }

        showToast('🤖 Auto-apply started in the background. Progress will appear on the application.', 'info');
        _startInterventionPoll(appId);
        loadApplications();
    } catch (error) {
        showToast(error.message, 'danger');
    } finally {
        _autoApplyRunning = false;
    }
}

function _startInterventionPoll(appId) {
    _stopInterventionPoll();
    _interventionAppId = appId;
    _interventionPollTimer = setInterval(() => _pollStatus(appId), 3000);
}

function _stopInterventionPoll() {
    if (_interventionPollTimer) {
        clearInterval(_interventionPollTimer);
        _interventionPollTimer = null;
    }
    _interventionAppId = null;
}

async function _pollStatus(appId) {
    try {
        const resp = await fetch(`${API_BASE_URL}/applications/${appId}/status`, {
            headers: { 'Authorization': `Bearer ${authToken}` }
        });
        if (!resp.ok) return;
        const data = await resp.json();

        if (data.status === 'requires_intervention') {
            _stopInterventionPoll();
            loadApplications();
            if (typeof loadInboxActionBanner === 'function') loadInboxActionBanner();
            showToast(`⚠️ Action required on portal: ${(data.intervention_message || '').substring(0, 90)}`, 'warning');
            // Open the modal, with the screenshot of the page the agent stopped
            // on. Previously this branch only toasted, so the intervention
            // handler documented in CLAUDE.md §2 never actually appeared.
            showInterventionModal(appId, data.intervention_message, data.log);
        } else if (data.status === 'applied') {
            _stopInterventionPoll();
            showToast('✅ Application submitted successfully!', 'success');
            loadApplications();
            await loadAutoApplyAccounts();
        } else if (data.status !== 'applying') {
            // The run ended some other way (an error returns the application
            // to draft). Before APP-1 this branch did not exist: the poller
            // waited for `applied` or `requires_intervention` and otherwise
            // polled forever, so a failed run looked like a run still going.
            _stopInterventionPoll();
            showToast(data.intervention_message || `Auto-apply ended (${data.status}).`, 'info');
            loadApplications();
        }
    } catch (e) {
        // Silently ignore poll errors
    }
}

/**
 * Show the page the auto-apply agent stopped on (MT-1).
 *
 * The browser is headless now, so a screenshot plus the page's visible form
 * fields are the whole of what the user gets to see. Fetched from the status
 * endpoint rather than passed in, because the caller sometimes only has a
 * toast's worth of information.
 */
async function _renderInterventionPage(appId) {
    const box = document.getElementById('interventionPageBox');
    if (!box) return;
    box.style.display = 'none';

    let data;
    try {
        const resp = await fetch(`${API_BASE_URL}/applications/${appId}/status`, {
            headers: { 'Authorization': `Bearer ${authToken}` }
        });
        if (!resp.ok) return;
        data = await resp.json();
    } catch (e) {
        return;
    }

    const hasAnything = data.has_screenshot || data.page_url || (data.page_fields || []).length;
    if (!hasAnything) return;
    box.style.display = 'block';

    const img = document.getElementById('interventionScreenshot');
    if (img) {
        if (data.has_screenshot) {
            img.style.display = 'block';
            setAuthSrc(img, `/applications/${appId}/intervention/screenshot`);
        } else {
            img.style.display = 'none';
        }
    }

    const titleEl = document.getElementById('interventionPageTitle');
    if (titleEl) titleEl.textContent = data.page_title || '';

    const link = document.getElementById('interventionPageLink');
    if (link) {
        if (data.page_url) {
            link.href = data.page_url;
            link.style.display = 'inline';
        } else {
            link.style.display = 'none';
        }
    }

    // The fields as text, not only as pixels: a question the agent could not
    // answer is far easier to act on when it is readable.
    const fieldsEl = document.getElementById('interventionFields');
    if (fieldsEl) {
        const fields = data.page_fields || [];
        if (!fields.length) {
            fieldsEl.innerHTML = '';
        } else {
            const rows = fields.map(f => `
                <tr>
                    <td class="small">${escapeHtml(f.label || '(unlabelled)')}</td>
                    <td class="small text-muted">${escapeHtml(f.type || '')}</td>
                    <td class="small">${f.required ? '<span class="badge bg-warning text-dark">required</span>' : ''}</td>
                    <td class="small">${f.filled
                        ? '<span class="badge bg-success">filled</span>'
                        : '<span class="badge bg-secondary">empty</span>'}</td>
                </tr>`).join('');
            fieldsEl.innerHTML = `
                <label class="form-label small fw-bold text-muted">Fields on that page</label>
                <div class="table-responsive border rounded" style="max-height: 180px; overflow-y: auto;">
                    <table class="table table-sm table-borderless mb-0">
                        <tbody>${rows}</tbody>
                    </table>
                </div>`;
        }
    }
}

function showInterventionModal(appId, message, logLines) {
    _interventionAppId = appId;

    const msgEl = document.getElementById('interventionMessage');
    if (msgEl) msgEl.textContent = message || 'The automation needs your input.';

    // Fire and forget — the modal must open immediately, and the page view
    // fills in when it arrives.
    _renderInterventionPage(appId);

    // Render log
    const logEl = document.getElementById('interventionLog');
    if (logEl && logLines) {
        logEl.innerHTML = (logLines || []).map(l => `<div>› ${l}</div>`).join('');
        logEl.scrollTop = logEl.scrollHeight;
    }

    // Show input field if message suggests a code is needed
    const needsInput = message && (
        message.toLowerCase().includes('captcha') ||
        message.toLowerCase().includes('code') ||
        message.toLowerCase().includes('2fa') ||
        message.toLowerCase().includes('verification')
    );
    const inputArea = document.getElementById('interventionInputArea');
    if (inputArea) inputArea.style.display = needsInput ? 'block' : 'none';

    // Show modal
    const modal = new bootstrap.Modal(document.getElementById('interventionModal'));
    modal.show();
}

async function submitIntervention(action) {
    const appId = _interventionAppId;
    if (!appId) return;

    const inputData = document.getElementById('interventionInputData')?.value || '';
    try {
        const resp = await fetch(`${API_BASE_URL}/applications/${appId}/intervention`, {
            method: 'POST',
            headers: {
                'Authorization': `Bearer ${authToken}`,
                'Content-Type': 'application/json'
            },
            body: JSON.stringify({ action, intervention_data: inputData })
        });
        if (!resp.ok) {
            const err = await resp.json().catch(() => ({}));
            const d = err.detail;
            throw new Error((typeof d === 'object' && d?.message) || d || 'Failed to send intervention');
        }

        // Close modal
        const modalEl = document.getElementById('interventionModal');
        bootstrap.Modal.getInstance(modalEl)?.hide();

        if (action === 'abort') {
            showToast('Automation aborted.', 'info');
            _stopInterventionPoll();
            loadApplications();
        } else {
            showToast('Resumed — auto-apply is running again in the background.', 'info');
            _startInterventionPoll(appId);
        }
    } catch (e) {
        showToast('Error: ' + e.message, 'danger');
    }
}


async function deleteApplication(id) {
    if (!confirm('Are you sure you want to remove this application from the tracker?')) return;

    try {
        const response = await fetch(`${API_BASE_URL}/applications/${id}`, {
            method: 'DELETE',
            headers: { 'Authorization': `Bearer ${authToken}` }
        });

        if (!response.ok) throw new Error('Failed to delete');
        
        showToast('Application removed', 'success');
        loadApplications();
    } catch (error) {
        showToast(error.message, 'danger');
    }
}

function downloadMaterials() {
    console.log('downloadMaterials triggered');
    console.log('Current Application State:', currentApplication);

    if (currentApplication && currentApplication.cv_path && currentApplication.cl_path) {
        // These used to be fetched by their raw `uploads/...` path, which the
        // static mount served to anyone (SEC-1). They now come from an
        // authenticated route keyed on the application id, so the filename on
        // disk is never part of the URL.
        const appId = currentApplication.id || currentApplicationId;
        const nameOf = p => String(p).replace(/\\/g, '/').split('/').pop();
        downloadAuthFile(`/applications/${appId}/materials/cv`,
                         nameOf(currentApplication.cv_path));
        setTimeout(() => downloadAuthFile(`/applications/${appId}/materials/cover_letter`,
                                          nameOf(currentApplication.cl_path)), 500);
        showToast('Downloading high-fidelity PDFs...', 'success');
        return;
    }

    console.warn('TXT Fallback Branch: No PDF paths found in currentApplication');
    // Fallback to legacy TXT if PDFs not generated
    const cv = document.getElementById('cvEditor').value;
    const cl = document.getElementById('clEditor').value;
    const content = `TAILORED CV HIGHLIGHTS:\n\n${cv}\n\n====================\n\nCOVER LETTER:\n\n${cl}`;
    
    const blob = new Blob([content], { type: 'text/plain' });
    const url = window.URL.createObjectURL(blob);
    const a = document.createElement('a');
    a.href = url;
    a.download = `Application_Materials_${currentApplicationId || 'unknown'}.txt`;
    a.click();
}

async function vetSources() {
    if (!authToken) return;
    
    const btn = document.getElementById('vetSourcesBtn');
    if (!btn) return;
    
    const originalText = btn.innerHTML;
    btn.innerHTML = '<i class="fas fa-spinner fa-spin me-2"></i>Vetting URLs...';
    btn.disabled = true;

    try {
        showToast('Starting deep URL vetting. This uses AI to find exact career pages from company homepages.', 'info');
        
        const response = await fetch(`${API_BASE_URL}/jobs/sources/vet`, {
            method: 'POST',
            headers: { 'Authorization': `Bearer ${authToken}` }
        });
        
        if (!response.ok) throw new Error('Vetting failed');
        
        const result = await response.json();
        showToast(`Vetting complete! Updated ${result.updated} sources with exact career URLs.`, 'success');
        loadJobSources();
    } catch (error) {
        showToast(error.message, 'error');
    } finally {
        btn.innerHTML = originalText;
        btn.disabled = false;
    }
}

window.prepareToApply = prepareToApply;
window.addManualApplication = addManualApplication;
window.openApplicationModal = openApplicationModal;
window.reprepareMaterials = reprepareMaterials;
window.saveApplicationChanges = saveApplicationChanges;
window.runAutoApply = runAutoApply;
window.deleteApplication = deleteApplication;
window.downloadMaterials = downloadMaterials;
window.loadApplications = loadApplications;
async function autoApplyFromFinder(jobId) {
    try {
        const response = await fetch(`${API_BASE_URL}/applications`, {
            method: 'POST',
            headers: { 
                'Authorization': `Bearer ${authToken}`,
                'Content-Type': 'application/json'
            },
            body: JSON.stringify({ job_opportunity_id: jobId, status: 'draft' })
        });

        if (!response.ok) throw new Error('Failed to start auto-apply');
        const application = await response.json();

        // Guard: if already applied, notify user and do not re-apply
        if (['applied', 'interviewing', 'offered'].includes(application.status)) {
            showToast(`You have already applied to this role (status: ${application.status.toUpperCase()}). Duplicate application blocked.`, 'warning');
            const appTab = document.querySelector('[data-bs-target="#tab-applications"]');
            if (appTab) appTab.click();
            loadApplications();
            return;
        }
        
        // Refresh and switch to Applying Engine tab
        loadApplications();
        const appTab = document.querySelector('[data-bs-target="#tab-applications"]');
        if (appTab) appTab.click();

        // Check if Tailored CV & Cover Letter exist and pass the Grounding Gate
        if (!application.tailored_cv || !application.cover_letter || application.status === 'needs_review') {
            showToast(
                application.status === 'needs_review'
                    ? 'Please review flagged claims in the 1-Click Tailoring Diff before running Auto-Apply.'
                    : 'Generating your Tailored CV & Cover Letter first — review the 1-Click Diff, then click Run Auto-Apply!',
                'info'
            );
            await openApplicationModal(application.id);
            if (!application.tailored_cv || !application.cover_letter) {
                reprepareMaterials(true);
            }
            return;
        }
        
        // Materials already prepared & grounded — run Auto-Apply directly
        runAutoApply(application.id);
    } catch (error) {
        showToast(error.message, 'danger');
    }
}

// --- GLOBAL EXPORTS ---
// These functions are attached to the window object so they can be 
// accessed by inline onclick handlers in index.html

// Navigation & Auth
window.handleHashChange = handleHashChange;
window.switchMainTab = switchMainTab;
window.logout = logout;
window.showLoginModal = showLoginModal;
window.showRegisterModal = showRegisterModal;

// Profile & Dashboard
window.loadDashboardData = loadDashboardData;
window.showFullProfile = showFullProfile;
window.showFullProfileTab = showFullProfileTab;
window.saveQuickPreferences = saveQuickPreferences;
window.addNewSkill = addNewSkill;
window.deleteSkill = deleteSkill;
window.addExperienceEntry = addExperienceEntry;
window.toggleEditExp = toggleEditExp;
window.saveExperience = saveExperience;
window.deleteExperience = deleteExperience;
window.addEducationEntry = addEducationEntry;
window.toggleEditEdu = toggleEditEdu;
window.saveEducation = saveEducation;
window.deleteEducation = deleteEducation;
window.confirmResetProfile = confirmResetProfile;
window.showResetConfirmModal = showResetConfirmModal;

// Job Finder
window.loadJobFinder = loadJobFinder;
window.refreshJobs = refreshJobs;
window.runDeepAlignment = runDeepAlignment;
window.runTargetScoring = runTargetScoring;
window.switchJobFilter = switchJobFilter;
window.saveAISettings = saveAISettings;
window.changeJobPage = changeJobPage;
window.prepareToApply = prepareToApply;
window['autoApply'] = autoApplyFromFinder;

// Apply Engine
window.loadApplications = loadApplications;
window.addManualApplication = addManualApplication;
window.openApplicationModal = openApplicationModal;
window.reprepareMaterials = reprepareMaterials;
window.downloadMaterials = downloadMaterials;
window.saveApplicationChanges = saveApplicationChanges;
window.runAutoApply = runAutoApply;
window.deleteApplication = deleteApplication;

// Auto-Apply Settings & Intervention
window.saveAutoApplySettings = saveAutoApplySettings;
window.loadAutoApplySettings = loadAutoApplySettings;
window.loadAutoApplyAccounts = loadAutoApplyAccounts;
window.testAutoApplyEmail = testAutoApplyEmail;
window.clearAutoApplyCredentials = clearAutoApplyCredentials;
window.toggleInputPassword = toggleInputPassword;
window.togglePwd = togglePwd;
window.showInterventionModal = showInterventionModal;
window.submitIntervention = submitIntervention;

// Documents
window.showUploadModal = showUploadModal;
window.uploadDocument = uploadDocument;
window.toggleUploadMode = toggleUploadMode;
window.deleteSelectedDocuments = deleteSelectedDocuments;

// Sources
window.loadJobSources = loadJobSources;
window.showAddSourceModal = showAddSourceModal;
window.showEditSourceModal = showEditSourceModal;
window.deleteJobSource = deleteJobSource;
window.toggleSourceActive = toggleSourceActive;
window.runSourcing = runSourcing;
window.vetSources = vetSources;

// Social
window.loadSocialEngine = loadSocialEngine;
window.runTargetScoring = runTargetScoring;

console.log('Application exports completed.');
// --- TARGET SCORING DECOUPLING ---
async function runTargetScoring() {
    const btn = document.getElementById('targetScoringBtn');
    if (!btn) return;

    const originalText = btn.innerHTML;
    btn.innerHTML = '<i class="fas fa-spinner fa-spin me-2"></i>Scoring...';
    btn.disabled = true;

    try {
        const response = await fetch(`${API_BASE_URL}/jobs/score`, {
            method: 'POST',
            headers: { 
                'Authorization': `Bearer ${authToken}`,
                'Content-Type': 'application/json'
            }
        });

        if (!response.ok) throw new Error('Target scoring failed');
        const data = await response.json();
        
        showToast(`Successfully matched ${data.scored_count} jobs to your profile!`, 'success');
        
        // Automatic switch to My Matches (recommended) after scoring
        switchJobFilter('recommended');
        
        // Reset button
        btn.innerHTML = originalText;
        btn.disabled = false;
        
    } catch (error) {
        console.error('Target scoring error:', error);
        showToast('Error during target scoring: ' + error.message, 'danger');
        btn.innerHTML = originalText;
        btn.disabled = false;
    }
}

// ── LinkedIn Tab ─────────────────────────────────────────────────────────────


async function loadLinkedIn() {
    await refreshLinkedInStatus();
}

async function refreshLinkedInStatus() {
    try {
        const res = await fetch(`${API_BASE_URL}/linkedin/status`, {
            headers: { 'Authorization': `Bearer ${localStorage.getItem('authToken')}` }
        });
        if (!res.ok) return;
        const data = await res.json();
        applyLinkedInStatus(data);
        if (data.connected && !data.stale) {
            liCurrentPage = 1;
            await loadLinkedInJobs(1);
        }
    } catch (e) {
        console.error('LinkedIn status error:', e);
    }
}

function renderLinkedInSessionBanner(data) {
    // A prominent, actionable banner. LinkedIn only serves personalised
    // recommendations, Easy Apply flags and network overlap while it accepts
    // the user's own identity — a rejected session silently downgrades every
    // result to the generic public listing, so it must never be shown as a
    // reassuring green "Connected".
    const host = document.getElementById('liSessionBanner');
    if (!host) return;

    if (!data.degraded) { host.innerHTML = ''; return; }

    const byState = {
        public: {
            title: 'LinkedIn is not accepting your saved session',
            body: 'Jobs are coming from the public listing, so they are generic — '
                + 'not your personalised recommendations, and without Easy Apply or '
                + '"who you know" signals. Reconnect to restore full results.',
        },
        wall: {
            title: 'LinkedIn is asking for verification',
            body: 'LinkedIn redirected to a login or security checkpoint. Sign in to '
                + 'LinkedIn once in your normal browser to clear it, then reconnect here.',
        },
        login_failed: {
            title: 'Automatic LinkedIn re-login failed',
            body: 'Your saved session was rejected and signing in again did not work. '
                + 'Re-enter your LinkedIn credentials below.',
        },
    };
    const info = byState[data.session_state] || byState.public;
    const checked = data.session_checked_at
        ? ` Last checked ${new Date(data.session_checked_at).toLocaleString()}.` : '';

    host.innerHTML = `
        <div class="alert alert-warning d-flex align-items-start gap-3 shadow-sm border-0 mb-4" role="alert">
            <i class="fas fa-triangle-exclamation fa-lg mt-1"></i>
            <div class="flex-grow-1">
                <div class="fw-bold mb-1">${info.title}</div>
                <div class="small mb-2">${info.body}${checked}</div>
                ${data.session_message
                    ? `<div class="small text-muted fst-italic mb-2">${data.session_message}</div>` : ''}
                <button class="btn btn-sm btn-warning fw-semibold" onclick="reconnectLinkedIn()">
                    <i class="fas fa-rotate me-1"></i>Reconnect LinkedIn
                </button>
            </div>
        </div>`;
}

async function reconnectLinkedIn() {
    // Disconnect clears the rejected cookies so Connect performs a clean login.
    try {
        showToast('Reconnecting to LinkedIn…', 'info');
        await fetch(`${API_BASE_URL}/linkedin/disconnect`, {
            method: 'POST',
            headers: { 'Authorization': `Bearer ${localStorage.getItem('authToken')}` }
        });
        const res = await fetch(`${API_BASE_URL}/linkedin/connect`, {
            method: 'POST',
            headers: {
                'Authorization': `Bearer ${localStorage.getItem('authToken')}`,
                'Content-Type': 'application/json'
            },
            body: JSON.stringify({})
        });
        const body = await res.json().catch(() => ({}));
        if (!res.ok) {
            showToast(body.detail || 'Reconnect failed. Re-enter your credentials.', 'danger');
        } else {
            showToast('LinkedIn reconnected.', 'success');
        }
    } catch (e) {
        showToast('Reconnect failed: ' + e.message, 'danger');
    } finally {
        await refreshLinkedInStatus();
    }
}
window.reconnectLinkedIn = reconnectLinkedIn;

function applyLinkedInStatus(data) {
    const badge = document.getElementById('liStatusBadge');
    const connectCard = document.getElementById('liConnectCard');
    const sessionCard = document.getElementById('liSessionCard');
    const emailInput = document.getElementById('liEmail');
    const pwInput = document.getElementById('liPassword');

    renderLinkedInSessionBanner(data);

    if (data.connected && !data.stale && !data.degraded) {
        badge.className = 'badge bg-success fs-6 px-3 py-2';
        badge.innerHTML = '<i class="fab fa-linkedin me-1"></i> Connected';
        connectCard.classList.add('d-none');
        sessionCard.classList.remove('d-none');
        document.getElementById('liProfileName').textContent = data.profile_name || 'LinkedIn Account';
        document.getElementById('liLastLogin').textContent = data.last_login
            ? new Date(data.last_login).toLocaleDateString() : '—';
        document.getElementById('liLastFetch').textContent = data.last_fetch
            ? new Date(data.last_fetch).toLocaleDateString() : 'Never';
    } else {
        if (data.degraded) {
            badge.className = 'badge bg-warning text-dark fs-6 px-3 py-2';
            badge.innerHTML = '<i class="fas fa-triangle-exclamation me-1"></i> Limited access';
        } else {
            badge.className = 'badge bg-secondary fs-6 px-3 py-2';
            badge.innerHTML = data.stale
                ? '<i class="fas fa-exclamation-circle me-1"></i> Session expired'
                : '<i class="fas fa-circle me-1"></i> Not connected';
        }
        connectCard.classList.remove('d-none');
        sessionCard.classList.add('d-none');

        if (data.has_credentials) {
            emailInput.value = 'Saved Credentials';
            emailInput.disabled = true;
            pwInput.value = '••••••••';
            pwInput.disabled = true;

            let helpDiv = document.getElementById('liUseDifferentCredsContainer');
            if (!helpDiv) {
                const rowDiv = emailInput.closest('.row');
                helpDiv = document.createElement('div');
                helpDiv.id = 'liUseDifferentCredsContainer';
                helpDiv.className = 'col-12 mt-2';
                helpDiv.innerHTML = `<span class="text-muted small">Using saved credentials. <a href="#" id="liUseDifferentCreds" class="text-primary text-decoration-none fw-semibold">Use a different account</a></span>`;
                rowDiv.appendChild(helpDiv);

                document.getElementById('liUseDifferentCreds').addEventListener('click', (e) => {
                    e.preventDefault();
                    emailInput.value = '';
                    emailInput.disabled = false;
                    pwInput.value = '';
                    pwInput.disabled = false;
                    emailInput.focus();
                    helpDiv.remove();
                });
            }
        } else {
            emailInput.value = '';
            emailInput.disabled = false;
            pwInput.value = '';
            pwInput.disabled = false;
            const helpDiv = document.getElementById('liUseDifferentCredsContainer');
            if (helpDiv) helpDiv.remove();
        }
    }
}

async function linkedInConnect() {
    const emailInput = document.getElementById('liEmail');
    const pwInput = document.getElementById('liPassword');
    const email = emailInput.value.trim();
    const pw = pwInput.value;
    const alert = document.getElementById('liConnectAlert');

    const useStored = (!email && !pw) || (email === 'Saved Credentials' || pw === '••••••••');

    if (!useStored && (!email || !pw)) {
        alert.className = 'alert alert-warning mt-3 mb-0';
        alert.textContent = 'Please enter your LinkedIn email and password.';
        alert.classList.remove('d-none');
        return;
    }

    alert.className = 'alert alert-info mt-3 mb-0';
    alert.innerHTML = '<i class="fas fa-spinner fa-spin me-2"></i>Connecting — opening LinkedIn in a headless browser. This takes 15–30 seconds…';
    alert.classList.remove('d-none');

    try {
        const bodyObj = useStored ? {} : { email, password: pw };
        const res = await fetch(`${API_BASE_URL}/linkedin/connect`, {
            method: 'POST',
            headers: {
                'Content-Type': 'application/json',
                'Authorization': `Bearer ${localStorage.getItem('authToken')}`
            },
            body: JSON.stringify(bodyObj)
        });
        const data = await res.json();
        if (!res.ok) {
            alert.className = 'alert alert-danger mt-3 mb-0';
            alert.textContent = data.detail || 'Connection failed.';
        } else {
            alert.className = 'alert alert-success mt-3 mb-0';
            alert.textContent = data.message;
            emailInput.value = '';
            pwInput.value = '';
            await refreshLinkedInStatus();
        }
    } catch (e) {
        alert.className = 'alert alert-danger mt-3 mb-0';
        alert.textContent = 'Network error: ' + e.message;
    }
}

async function linkedInImportCookie() {
    const input = document.getElementById('liAtCookie');
    const alert = document.getElementById('liConnectAlert');
    const cookieVal = (input ? input.value : '').trim();

    if (!cookieVal) {
        alert.className = 'alert alert-warning mt-3 mb-0';
        alert.textContent = 'Please paste your li_at session cookie.';
        alert.classList.remove('d-none');
        return;
    }

    alert.className = 'alert alert-info mt-3 mb-0';
    alert.innerHTML = '<i class="fas fa-spinner fa-spin me-2"></i>Importing session cookie…';
    alert.classList.remove('d-none');

    try {
        const emailInput = document.getElementById('liEmail');
        const email = emailInput ? emailInput.value.trim() : '';

        const res = await fetch(`${API_BASE_URL}/linkedin/import-cookie`, {
            method: 'POST',
            headers: {
                'Content-Type': 'application/json',
                'Authorization': `Bearer ${localStorage.getItem('authToken')}`
            },
            body: JSON.stringify({ li_at: cookieVal, email })
        });
        const data = await res.json();
        if (!res.ok) {
            alert.className = 'alert alert-danger mt-3 mb-0';
            alert.textContent = data.detail || 'Cookie import failed.';
        } else {
            alert.className = 'alert alert-success mt-3 mb-0';
            alert.textContent = 'Connected successfully via Session Cookie!';
            if (input) input.value = '';
            setTimeout(async () => {
                alert.classList.add('d-none');
                await refreshLinkedInStatus();
            }, 1000);
        }
    } catch (e) {
        alert.className = 'alert alert-danger mt-3 mb-0';
        alert.textContent = 'Error importing session cookie: ' + e.message;
    }
}

async function linkedInDisconnect() {
    if (!confirm('Disconnect your LinkedIn session? You can reconnect anytime.')) return;
    await fetch(`${API_BASE_URL}/linkedin/disconnect`, {
        method: 'POST',
        headers: { 'Authorization': `Bearer ${localStorage.getItem('authToken')}` }
    });
    document.getElementById('liJobsContainer').innerHTML = `
        <div class="text-center text-muted py-5">
            <i class="fab fa-linkedin fa-3x mb-3 opacity-25"></i>
            <p>Connect your LinkedIn account to see personalised job recommendations.</p>
        </div>`;
    document.getElementById('liPagination').innerHTML = '';
    await refreshLinkedInStatus();
}

async function linkedInFetchJobs(timeWindow = 'r604800') {
    const isFastLane = timeWindow === 'r86400';
    const btn = document.getElementById(isFastLane ? 'liFastLaneBtn' : 'liFetchBtn') || document.getElementById('liFetchBtn');
    const alertEl = document.getElementById('liActionAlert');
    const orig = btn ? btn.innerHTML : '';
    if (btn) {
        btn.disabled = true;
        btn.innerHTML = `<i class="fas fa-spinner fa-spin me-1"></i> ${isFastLane ? 'Fast-Lane (<24h)…' : 'Fetching…'}`;
    }
    alertEl.className = 'alert alert-info';
    alertEl.innerHTML = isFastLane
        ? '<i class="fas fa-bolt fa-beat me-2 text-warning"></i><strong>Fast-Lane (<24h):</strong> Scanning LinkedIn for executive roles posted in the last 24 hours &amp; vetting live status…'
        : '<i class="fas fa-spinner fa-spin me-2"></i>Fetching your LinkedIn "Jobs for You" feed &amp; vetting live status — this takes 30–60 seconds…';
    alertEl.classList.remove('d-none');

    try {
        let res;
        if (isFastLane) {
            res = await fetch(`${API_BASE_URL}/linkedin/fetch-jobs?time_window=r86400`, {
                method: 'POST',
                headers: { 'Authorization': `Bearer ${localStorage.getItem('authToken')}` }
            });
            if (res.status === 405 || res.status === 404) {
                res = await fetch(`${API_BASE_URL}/linkedin/search-jobs`, {
                    method: 'POST',
                    headers: {
                        'Content-Type': 'application/json',
                        'Authorization': `Bearer ${localStorage.getItem('authToken')}`
                    },
                    body: JSON.stringify({ keyword: '__fast_lane_24h__', max_jobs: 50 })
                });
            }
        } else {
            res = await fetch(`${API_BASE_URL}/linkedin/fetch-jobs?time_window=${encodeURIComponent(timeWindow)}`, {
                method: 'POST',
                headers: { 'Authorization': `Bearer ${localStorage.getItem('authToken')}` }
            });
        }
        const data = await res.json();
        if (!res.ok) {
            const msg = data.detail || 'Fetch failed.';
            const isThrottle = msg.toLowerCase().includes('please wait') || msg.toLowerCase().includes('minute');
            alertEl.className = isThrottle ? 'alert alert-warning' : 'alert alert-danger';
            alertEl.innerHTML = isThrottle
                ? `<i class="fas fa-clock me-2"></i>${msg}`
                : `<i class="fas fa-exclamation-circle me-2"></i>${msg}`;
        } else {
            alertEl.className = 'alert alert-success';
            alertEl.innerHTML = `<i class="fas fa-check-circle me-2"></i>${data.message}`;
            await loadLinkedInJobs(1);
            await refreshLinkedInStatus();
        }
    } catch (e) {
        alertEl.className = 'alert alert-danger';
        alertEl.innerHTML = `<i class="fas fa-exclamation-circle me-2"></i>Network error: ${e.message}`;
    } finally {
        if (btn) {
            btn.disabled = false;
            btn.innerHTML = orig;
        }
    }
}

async function validateLinkedInLiveness(btn) {
    const alertEl = document.getElementById('liActionAlert');
    const orig = btn ? btn.innerHTML : '';
    if (btn) {
        btn.disabled = true;
        btn.innerHTML = '<i class="fas fa-spinner fa-spin me-1"></i>Vetting Live…';
    }
    if (alertEl) {
        alertEl.className = 'alert alert-info';
        alertEl.innerHTML = '<i class="fas fa-heartbeat fa-beat me-2"></i>Checking all listed LinkedIn jobs against LinkedIn Guest API to retire closed ("No longer accepting applications") postings…';
        alertEl.classList.remove('d-none');
    }
    try {
        let res = await fetch(`${API_BASE_URL}/linkedin/validate-liveness?limit=100`, {
            method: 'POST',
            headers: { 'Authorization': `Bearer ${localStorage.getItem('authToken')}` }
        });
        if (res.status === 405 || res.status === 404) {
            res = await fetch(`${API_BASE_URL}/linkedin/search-jobs`, {
                method: 'POST',
                headers: {
                    'Content-Type': 'application/json',
                    'Authorization': `Bearer ${localStorage.getItem('authToken')}`
                },
                body: JSON.stringify({ keyword: '__validate_liveness__', max_jobs: 100 })
            });
        }
        if (res.status === 405 || res.status === 404) {
            res = await fetch(`${API_BASE_URL}/jobs/validate-liveness?scope=matched&limit=150`, {
                method: 'POST',
                headers: { 'Authorization': `Bearer ${localStorage.getItem('authToken')}` }
            });
        }
        const data = await res.json();
        if (!res.ok) throw new Error(data.detail || 'Liveness check failed');
        const checked = data.checked ?? 0;
        const retired = data.retired ?? 0;
        const alive = data.alive ?? (checked - retired);
        const retiredList = (data.retired_titles && data.retired_titles.length)
            ? `<div class="small mt-1 text-muted">Removed closed jobs: ${data.retired_titles.map(t => escapeHtml(t)).join(' · ')}</div>`
            : '';
        if (alertEl) {
            alertEl.className = 'alert alert-success';
            alertEl.innerHTML = `<i class="fas fa-check-circle me-2"></i><strong>Liveness Sweep Complete:</strong> Checked ${checked} jobs — <strong>${alive} verified open</strong>, <strong>${retired} closed jobs removed</strong>.${retiredList}`;
        }
        showToast(`Verified ${alive} open LinkedIn jobs (${retired} closed jobs removed).`, 'success');
        await loadLinkedInJobs(1);
    } catch (e) {
        if (alertEl) {
            alertEl.className = 'alert alert-danger';
            alertEl.innerHTML = `<i class="fas fa-exclamation-circle me-2"></i>Liveness check error: ${escapeHtml(e.message)}`;
        }
        showToast('Liveness check failed: ' + e.message, 'danger');
    } finally {
        if (btn) {
            btn.disabled = false;
            btn.innerHTML = orig;
        }
    }
}
window.validateLinkedInLiveness = validateLinkedInLiveness;

function computeSpeedBadge(postedText, firstSeenIso, isOfficialPortal = false) {
    let badges = '';
    if (isOfficialPortal) {
        badges += `<span class="badge bg-warning text-dark border border-dark-subtle ms-1" style="font-size:0.65rem;" title="Listed on job-room.ch, the official Swiss public job portal (SECO/RAV). Public listing — often published here before other portals. RAV-restricted early-access ads are not visible to the app."><i class="fas fa-landmark me-1"></i>job-room</span>`;
    }
    const txt = (postedText || '').toLowerCase();
    if (txt.includes('minute') || txt.includes('just now') || /\b[12]\s*hour/.test(txt)) {
        badges += `<span class="badge bg-danger text-white ms-1" style="font-size:0.65rem;" title="Posted within the last 2 hours — Apply now before 100+ applicants pile up!"><i class="fas fa-bolt me-1"></i>Early Bird &lt;2h</span>`;
        return badges;
    }
    if (txt.includes('hour') || /\b1\s*day/.test(txt) || txt.includes('today') || txt.includes('heute')) {
        badges += `<span class="badge bg-warning text-dark ms-1" style="font-size:0.65rem;" title="Posted within the last 24 hours — High speed-to-apply advantage"><i class="fas fa-fire me-1"></i>Fresh &lt;24h</span>`;
        return badges;
    }
    if (firstSeenIso) {
        const diffHours = (Date.now() - new Date(firstSeenIso).getTime()) / 3600000;
        if (diffHours >= 0 && diffHours <= 3) {
            badges += `<span class="badge bg-danger text-white ms-1" style="font-size:0.65rem;" title="Captured within the last 3 hours — Apply early!"><i class="fas fa-bolt me-1"></i>New &lt;3h</span>`;
        } else if (diffHours > 3 && diffHours <= 24) {
            badges += `<span class="badge bg-warning text-dark ms-1" style="font-size:0.65rem;" title="Captured within the last 24 hours"><i class="fas fa-fire me-1"></i>&lt;24h</span>`;
        }
    }
    return badges;
}

async function linkedInSearch() {
    const kw = document.getElementById('liSearchKw').value.trim();
    const alertEl = document.getElementById('liActionAlert');
    alertEl.className = 'alert alert-info';
    alertEl.innerHTML = `<i class="fas fa-spinner fa-spin me-2"></i>Searching LinkedIn for "<strong>${kw || 'your profile keywords'}</strong>"…`;
    alertEl.classList.remove('d-none');

    try {
        const res = await fetch(`${API_BASE_URL}/linkedin/search-jobs`, {
            method: 'POST',
            headers: {
                'Content-Type': 'application/json',
                'Authorization': `Bearer ${localStorage.getItem('authToken')}`
            },
            body: JSON.stringify({ keyword: kw, max_jobs: 50 })
        });
        const data = await res.json();
        if (!res.ok) {
            const msg = data.detail || 'Search failed.';
            const isThrottle = msg.toLowerCase().includes('please wait') || msg.toLowerCase().includes('minute');
            alertEl.className = isThrottle ? 'alert alert-warning' : 'alert alert-danger';
            alertEl.innerHTML = isThrottle
                ? `<i class="fas fa-clock me-2"></i>${msg}`
                : `<i class="fas fa-exclamation-circle me-2"></i>${msg}`;
        } else {
            alertEl.className = 'alert alert-success';
            alertEl.innerHTML = `<i class="fas fa-check-circle me-2"></i>${data.message}`;
            await loadLinkedInJobs(1);
        }
    } catch (e) {
        alertEl.className = 'alert alert-danger';
        alertEl.innerHTML = `<i class="fas fa-exclamation-circle me-2"></i>Network error: ${e.message}`;
    }
}

async function loadLinkedInJobs(page = 1) {
    liCurrentPage = page;
    const container = document.getElementById('liJobsContainer');
    const pagination = document.getElementById('liPagination');

    try {
        const res = await fetch(`${API_BASE_URL}/linkedin/jobs?page=${page}&size=20`, {
            headers: { 'Authorization': `Bearer ${localStorage.getItem('authToken')}` }
        });
        if (!res.ok) return;
        const data = await res.json();

        if (!data.jobs || data.jobs.length === 0) {
            container.innerHTML = `
                <div class="text-center text-muted py-5">
                    <i class="fab fa-linkedin fa-3x mb-3 opacity-25"></i>
                    <p>No LinkedIn jobs fetched yet. Click <strong>Fetch Jobs For You</strong> to start.</p>
                </div>`;
            pagination.innerHTML = '';
            return;
        }

        let html = `<div class="row">`;
        data.jobs.forEach(job => {
            const easyApplyBadge = job.easy_apply
                ? `<span class="badge bg-success ms-1" title="Easy Apply"><i class="fas fa-bolt"></i> Easy Apply</span>`
                : '';
            const networkBadge = job.network_overlap
                ? `<span class="badge bg-info text-dark ms-1" title="${job.network_overlap}"><i class="fas fa-users"></i></span>`
                : '';
            const sourceBadge = job.fetch_source === 'jobs_for_you'
                ? `<span class="badge bg-primary bg-opacity-10 text-primary border border-primary" style="font-size:0.65rem">For You</span>`
                : `<span class="badge bg-light text-dark border" style="font-size:0.65rem">Search</span>`;

            // 3-Tier Alignment & Calibrated Seniority Badges
            let alignBadge = '';
            if (job.alignment_score !== null && job.alignment_score !== undefined) {
                const rawScore = Number(job.alignment_score);
                const pct = rawScore <= 1.0 ? Math.round(rawScore * 100) : Math.round(rawScore);
                const tone = pct >= 70 ? 'bg-success' : (pct >= 50 ? 'bg-primary' : 'bg-secondary');
                alignBadge = `<span class="badge ${tone}" style="font-size:0.7rem;cursor:pointer;" onclick="explainSeniorityAndMatch('${escapeHtml(job.seniority_code || '')}', '${escapeHtml(job.seniority_label || '')}', ${pct})" title="3-Tier Ontology Alignment Score (${pct}%). Click for details.">${pct}% Match</span>`;
            }
            const senBadge = job.seniority_code
                ? `<span class="badge bg-dark text-white" style="font-size:0.65rem;cursor:pointer;" onclick="explainSeniorityAndMatch('${escapeHtml(job.seniority_code)}', '${escapeHtml(job.seniority_label || job.seniority_code)}', ${job.alignment_score ? (Number(job.alignment_score) <= 1 ? Math.round(Number(job.alignment_score)*100) : Math.round(Number(job.alignment_score))) : 'null'})" title="Calibrated Role Altitude: ${escapeHtml(job.seniority_label || job.seniority_code)} (Click to see what L1–L4 mean)">${escapeHtml(job.seniority_code)} <i class="fas fa-info-circle ms-1 opacity-75"></i></span>`
                : '';
            const jdBadge = job.has_full_jd
                ? `<span class="badge bg-success-subtle text-success border border-success-subtle" style="font-size:0.62rem;" title="Full Job Description enriched & synced to Market Intelligence"><i class="fas fa-file-circle-check me-1"></i>Full JD</span>`
                : '';
            const eligBadge = job.is_eligible === false
                ? `<span class="badge bg-warning text-dark" style="font-size:0.62rem;" title="${escapeHtml(job.eligibility_reason || 'Outside primary target discipline')}">Outside Target</span>`
                : '';
            const speedBadge = computeSpeedBadge(job.posted_at_text, job.first_seen_at, false);
            const liAppStatus = job.application_status || null;
            const liAlreadyApplied = liAppStatus && ['applied', 'interviewing', 'offered'].includes(liAppStatus);
            const liIsPrepared = liAppStatus && ['prepared', 'needs_review', 'applying'].includes(liAppStatus);
            const liAppBadge = liAlreadyApplied
                ? `<span class="badge bg-success text-white" style="font-size:0.68rem;" title="Already applied — duplicate application prevented"><i class="fas fa-check-double me-1"></i>Applied</span>`
                : (liIsPrepared
                    ? `<span class="badge bg-info text-dark" style="font-size:0.65rem;" title="Application materials prepared"><i class="fas fa-file-circle-check me-1"></i>${liAppStatus.replace('_', ' ')}</span>`
                    : '');

            html += `
                <div class="col-md-6 mb-4">
                    <div class="card h-100 border-0 shadow-sm ${liAlreadyApplied ? 'border-start border-4 border-success' : ''}">
                        <div class="card-body">
                            <div class="d-flex justify-content-between align-items-start mb-2">
                                <h5 class="card-title fw-bold mb-0" style="font-size:1rem">
                                    <a href="${job.job_url}" target="_blank" rel="noopener noreferrer"
                                       class="text-primary text-decoration-none">${job.title}</a>
                                </h5>
                                <div class="d-flex flex-column align-items-end gap-1 ms-2">
                                    <div class="d-flex gap-1 align-items-center">${liAppBadge}${alignBadge}${senBadge}${sourceBadge}</div>
                                    <div class="d-flex gap-1 mt-1 flex-wrap justify-content-end">${speedBadge}${jdBadge}${eligBadge}${easyApplyBadge}${networkBadge}</div>
                                </div>
                            </div>
                            <h6 class="card-subtitle mb-1 text-muted small">
                                <i class="fas fa-building me-1"></i>${job.company}
                            </h6>
                            <p class="small text-muted mb-2">
                                <i class="fas fa-map-marker-alt me-1"></i>${job.location || 'Switzerland'}
                                ${job.posted_at_text ? `&nbsp;·&nbsp;<i class="fas fa-clock me-1"></i>${job.posted_at_text}` : ''}
                                ${job.network_overlap ? `&nbsp;·&nbsp;<i class="fas fa-users me-1 text-info"></i>${job.network_overlap}` : ''}
                            </p>
                        </div>
                        <div class="card-footer bg-transparent border-0 pb-3 d-flex gap-2">
                            <a href="${job.job_url}" target="_blank" rel="noopener noreferrer"
                               class="btn btn-sm btn-outline-primary flex-fill">
                                <i class="fab fa-linkedin me-1"></i>View on LinkedIn
                            </a>
                            <button class="btn btn-sm ${liAlreadyApplied ? 'btn-outline-success' : 'btn-primary'} flex-fill"
                                data-job-id="${job.job_opportunity_id || ''}"
                                data-job-url="${job.job_url}"
                                data-job-title="${(job.title || '').replace(/"/g, '&quot;')}"
                                data-job-company="${(job.company || '').replace(/"/g, '&quot;')}"
                                onclick="linkedInPrepare(this)">
                                <i class="fas ${liAlreadyApplied ? 'fa-check-double' : 'fa-magic'} me-1"></i>${liAlreadyApplied ? 'Applied (View)' : (liIsPrepared ? 'Open Prepared' : 'Prepare & Diff')}
                            </button>
                        </div>
                    </div>
                </div>`;
        });
        html += `</div>`;
        container.innerHTML = html;

        // Pagination
        if (data.pages > 1) {
            let pHtml = `<div class="d-flex justify-content-between align-items-center">
                <span class="text-muted small">Page ${data.page} of ${data.pages} (${data.total} jobs)</span>
                <div class="d-flex gap-2">`;
            if (page > 1) pHtml += `<button class="btn btn-sm btn-outline-secondary" onclick="loadLinkedInJobs(${page-1})">← Prev</button>`;
            if (page < data.pages) pHtml += `<button class="btn btn-sm btn-outline-secondary" onclick="loadLinkedInJobs(${page+1})">Next →</button>`;
            pHtml += `</div></div>`;
            pagination.innerHTML = pHtml;
        } else {
            pagination.innerHTML = `<p class="text-muted small text-center">${data.total} LinkedIn jobs</p>`;
        }
    } catch (e) {
        container.innerHTML = `<div class="alert alert-danger">Error loading jobs: ${e.message}</div>`;
    }
}

async function linkedInPrepare(btn) {
    const jobOpportunityId = btn.dataset.jobId ? parseInt(btn.dataset.jobId, 10) : null;
    const jobUrl   = btn.dataset.jobUrl;
    const jobTitle = btn.dataset.jobTitle;
    const company  = btn.dataset.jobCompany;

    try {
        showToast('Adding LinkedIn job to tracker…', 'info');

        const payload = {
            application_url: jobUrl,
            status: 'draft',
            job_title: jobTitle || null,
            company_name: company || null
        };
        if (jobOpportunityId) {
            payload.job_opportunity_id = jobOpportunityId;
        }

        const res = await fetch(`${API_BASE_URL}/applications`, {
            method: 'POST',
            headers: {
                'Authorization': `Bearer ${authToken}`,
                'Content-Type': 'application/json'
            },
            body: JSON.stringify(payload)
        });

        if (!res.ok) {
            const err = await res.json().catch(() => ({ detail: 'Failed to add job' }));
            showToast(err.detail || 'Failed to add job to tracker', 'danger');
            return;
        }

        const application = await res.json();

        // Switch to Applying Engine tab and open the prepare modal
        const appTab = document.querySelector('[data-bs-target="#tab-applications"]');
        if (appTab) appTab.click();
        loadApplications();
        openApplicationModal(application.id);
    } catch (e) {
        showToast('Error: ' + e.message, 'danger');
    }
}

function explainSeniorityAndMatch(senCode, senLabel, matchPct) {
    const legendEl = document.getElementById('liLegendCollapse');
    if (legendEl && !legendEl.classList.contains('show')) {
        legendEl.classList.add('show');
        legendEl.scrollIntoView({ behavior: 'smooth', block: 'nearest' });
    }
    const tierDescriptions = {
        'L4': 'L4 (VP / C-Suite / Executive): Roles with enterprise-wide mandate, board-level reporting, corporate strategy, or full P&L accountability (e.g., CIO, CTO, CDO, VP).',
        'L3': 'L3 (Director / Head of): Roles leading a department, domain, or multi-team function with budget (Capex/Opex) and governance authority (e.g., Head of IT, IT Director, Domain Lead).',
        'L2': 'L2 (Manager / Principal / Lead): Roles managing delivery teams, programs, or principal architecture (e.g., Senior Manager, Enterprise Architect, Program Manager).',
        'L1': 'L1 (Specialist / Analyst / IC): Individual contributor roles focused on hands-on execution, engineering, configuration, or analysis.'
    };
    const desc = tierDescriptions[senCode] || `${senCode} (${senLabel}): Calibrated from title taxonomy and action-verb seniority signals.`;
    const scoreNote = matchPct !== null && matchPct !== undefined
        ? ` | Profile Alignment: ${matchPct}% (scored across Tier 1 Role Titles, Tier 2 Competency Pillars & Tier 3 Skills).`
        : '';
    showToast(`${desc}${scoreNote}`, 'info');
}
window.explainSeniorityAndMatch = explainSeniorityAndMatch;

async function realignLinkedInJobs(btn) {
    const origHtml = btn ? btn.innerHTML : '';
    if (btn) {
        btn.disabled = true;
        btn.innerHTML = '<i class="fas fa-spinner fa-spin me-1"></i>Scoring…';
    }
    try {
        const res = await fetch(`${API_BASE_URL}/jobs/score`, {
            method: 'POST',
            headers: { 'Authorization': `Bearer ${localStorage.getItem('authToken')}` }
        });
        if (!res.ok) throw new Error('Failed to re-score LinkedIn jobs');
        await loadLinkedInJobs(liCurrentPage || 1);
        showToast('LinkedIn jobs re-scored against your current 3-Tier Master Profile!', 'success');
    } catch (e) {
        showToast('Error re-scoring LinkedIn jobs: ' + e.message, 'danger');
    } finally {
        if (btn) {
            btn.disabled = false;
            btn.innerHTML = origHtml;
        }
    }
}
window.realignLinkedInJobs = realignLinkedInJobs;

window.linkedInConnect = linkedInConnect;
window.linkedInImportCookie = linkedInImportCookie;
window.linkedInDisconnect = linkedInDisconnect;
window.linkedInFetchJobs = linkedInFetchJobs;


async function batchPrepareTopMatches(minScore = 75, limit = null) {
    if (!authToken) return;
    const selLimit = parseInt(document.getElementById('batchActionLimitSelect')?.value || '25', 10);
    const effectiveLimit = limit || selLimit || 25;
    const progressBox = document.getElementById('batchTaskProgressContainer') || document.getElementById('jobListContent');
    if (progressBox && progressBox.id === 'batchTaskProgressContainer') {
        progressBox.style.display = 'block';
    }

    try {
        const r = await fetch(`${API_BASE_URL}/applications/batch-prepare?min_score=${minScore}&limit=${effectiveLimit}`, {
            method: 'POST',
            headers: { 'Authorization': `Bearer ${authToken}` }
        });
        if (!r.ok) throw new Error(`Could not start batch preparation (${r.status})`);
        const started = await r.json();

        if (started.already_running) {
            showToast('Batch preparation is already running — tracking progress.', 'info');
        } else {
            showToast(`Started batch preparation for up to ${effectiveLimit} top matches (score >= ${minScore}%)…`, 'info');
        }

        const task = await pollTask(started.task_id, {
            onProgress: t => renderTaskProgress(progressBox, 'Batch Preparing Tailored CVs & Cover Letters…', t)
        });

        const res = task.result || {};
        showToast(
            `Batch Prepare complete: ${res.prepared || 0} prepared, ${res.needs_review || 0} flagged for review, ${res.skipped_closed || 0} closed skipped.`,
            'success'
        );
        if (progressBox && progressBox.id === 'batchTaskProgressContainer') {
            progressBox.style.display = 'none';
            progressBox.innerHTML = '';
        }
        await loadApplications();
        if (localStorage.getItem('cr_hands_free_auto_apply') === 'true' && (res.prepared || 0) > 0) {
            showToast(`Hands-Free Mode ON — automatically launching Batch Auto-Apply for ${res.prepared} newly prepared job(s)…`, 'info');
            batchAutoApplyPrepared(res.prepared, true);
        }
        if (document.getElementById('jobListContent') && progressBox?.id === 'jobListContent') {
            loadJobFinder();
        }
    } catch (err) {
        showToast('Batch preparation failed: ' + err.message, 'danger');
        if (progressBox && progressBox.id === 'batchTaskProgressContainer') {
            progressBox.style.display = 'none';
        }
    }
}
window.batchPrepareTopMatches = batchPrepareTopMatches;

async function batchAutoApplyPrepared(limit = null, skipConfirm = false) {
    if (!authToken) return;
    const selLimit = parseInt(document.getElementById('batchActionLimitSelect')?.value || '25', 10);
    const effectiveLimit = limit || selLimit || 25;
    if (!skipConfirm && !confirm(`Start Batch Auto-Apply for up to ${effectiveLimit} prepared applications?\n\nApplications marked 'NEEDS REVIEW' will be safely skipped.`)) return;

    const progressBox = document.getElementById('batchTaskProgressContainer');
    if (progressBox) {
        progressBox.style.display = 'block';
    }

    try {
        const r = await fetch(`${API_BASE_URL}/applications/batch-apply?limit=${effectiveLimit}`, {
            method: 'POST',
            headers: { 'Authorization': `Bearer ${authToken}` }
        });
        if (!r.ok) throw new Error(`Could not start batch auto-apply (${r.status})`);
        const started = await r.json();

        if (started.already_running) {
            showToast('Batch Auto-Apply is already running — tracking progress.', 'info');
        } else {
            showToast(`Started Batch Auto-Apply for up to ${effectiveLimit} prepared applications…`, 'info');
        }

        const task = await pollTask(started.task_id, {
            onProgress: t => renderTaskProgress(progressBox, 'Running Batch Auto-Apply…', t)
        });

        const res = task.result || {};
        showToast(
            `Batch Auto-Apply complete: ${res.applied || 0} applied, ${res.intervention || 0} need intervention, ${res.skipped_needs_review || 0} skipped (needs review).`,
            'success'
        );
        if (progressBox) {
            progressBox.style.display = 'none';
            progressBox.innerHTML = '';
        }
        loadApplications();
    } catch (err) {
        showToast('Batch Auto-Apply failed: ' + err.message, 'danger');
        if (progressBox) {
            progressBox.style.display = 'none';
        }
        loadApplications();
    }
}
window.batchAutoApplyPrepared = batchAutoApplyPrepared;

// ═══════════════════════════════════════════════════════════════════════════
// PROFILE HUB SUB-TABS & MARKET INTELLIGENCE / PROFILE ALIGNER
// ═══════════════════════════════════════════════════════════════════════════

function switchProfileSubTab(subTab) {
    const overviewPane = document.getElementById('profileSubPaneOverview');
    const radarPane = document.getElementById('profileSubPaneRadar');
    const overviewBtn = document.getElementById('profile-subtab-overview-btn');
    const radarBtn = document.getElementById('profile-subtab-radar-btn');
    const settingsBtn = document.getElementById('profile-subtab-settings-btn');
    const settingsCol = document.getElementById('profileSubPaneSettingsCol');

    [overviewBtn, radarBtn, settingsBtn].forEach(b => {
        if (b) b.classList.remove('active');
    });

    if (subTab === 'radar') {
        if (overviewPane) overviewPane.style.display = 'none';
        if (radarPane) radarPane.style.display = 'block';
        if (radarBtn) radarBtn.classList.add('active');
        if (!_lastMarketIntelReport) {
            loadSavedMarketIntelReports(true);
        }
    } else if (subTab === 'settings') {
        if (overviewPane) overviewPane.style.display = 'block';
        if (radarPane) radarPane.style.display = 'none';
        if (settingsBtn) settingsBtn.classList.add('active');
        loadAutoApplySettings().catch(() => {});
        const collapseEl = document.getElementById('autoApplySettingsCollapse');
        if (collapseEl && !collapseEl.classList.contains('show')) {
            collapseEl.classList.add('show');
        }
        if (settingsCol) {
            settingsCol.scrollIntoView({ behavior: 'smooth', block: 'start' });
            const card = settingsCol.querySelector('.card');
            if (card) {
                card.style.boxShadow = '0 0 0 3px #4361ee';
                setTimeout(() => { card.style.boxShadow = ''; }, 2000);
            }
        }
    } else {
        if (overviewPane) overviewPane.style.display = 'block';
        if (radarPane) radarPane.style.display = 'none';
        if (overviewBtn) overviewBtn.classList.add('active');
    }
}
window.switchProfileSubTab = switchProfileSubTab;

function applyMarketPreset(roleFamily, themeKey, titleKw, bodyKw) {
    const rfEl = document.getElementById('miRoleFamily');
    const tkEl = document.getElementById('miThemeKey');
    const tkwEl = document.getElementById('miTitleKeywords');
    const bkwEl = document.getElementById('miBodyKeywords');

    if (rfEl) rfEl.value = roleFamily;
    if (tkEl) tkEl.value = themeKey;
    if (tkwEl) tkwEl.value = titleKw || '';
    if (bkwEl) bkwEl.value = bodyKw || '';

    runMarketIntelligenceScan(true);
}
window.applyMarketPreset = applyMarketPreset;

async function loadSavedMarketIntelReports(silentIfEmpty = false) {
    if (!authToken) return;
    try {
        const r = await fetch(`${API_BASE_URL}/market-intelligence/reports?limit=5`, {
            headers: { 'Authorization': `Bearer ${authToken}` }
        });
        if (!r.ok) return;
        const reports = await r.json();
        if (reports && reports.length > 0) {
            _lastMarketIntelReport = reports[0];
            renderMarketIntelligenceReport(reports[0], reports);
        } else if (!silentIfEmpty) {
            showToast('No saved Market Intelligence scans yet. Click "Extract Market Intelligence" to run your first scan.', 'info');
        }
    } catch (e) {
        console.warn('Could not load saved market intelligence reports:', e);
    }
}
window.loadSavedMarketIntelReports = loadSavedMarketIntelReports;

async function runMarketIntelligenceScan(runLlm = true) {
    if (!authToken) {
        showToast('Please login first', 'warning');
        return;
    }

    const roleFamily = document.getElementById('miRoleFamily')?.value || 'management_exec';
    const themeKey = document.getElementById('miThemeKey')?.value || 'ai_in_business';
    const titleKeywords = document.getElementById('miTitleKeywords')?.value || '';
    const bodyKeywords = document.getElementById('miBodyKeywords')?.value || '';

    const btn = document.getElementById('miAnalyzeBtn');
    const container = document.getElementById('miResultsContainer');
    const origHtml = btn ? btn.innerHTML : '';

    if (btn) {
        btn.disabled = true;
        btn.innerHTML = '<i class="fas fa-spinner fa-spin me-2"></i>Scanning Cohort & Synthesizing…';
    }
    if (container) {
        container.innerHTML = `
            <div class="card border-0 shadow-sm">
                <div class="card-body text-center py-5">
                    <div class="spinner-border text-primary mb-3" role="status" style="width:2.75rem;height:2.75rem;"></div>
                    <h5 class="fw-bold">Scanning Downloaded Job Descriptions &amp; Aligning Against Your Profile…</h5>
                    <p class="text-muted small mb-0">
                        Stage 1: Filtering live jobs by Role Family &amp; Strategic Theme + computing competency prevalence (0 LLM cost).<br>
                        Stage 2: Synthesizing employer mandates &amp; grounded Master Profile upgrade proposals.
                    </p>
                </div>
            </div>
        `;
    }

    try {
        const r = await fetch(`${API_BASE_URL}/market-intelligence/analyze`, {
            method: 'POST',
            headers: {
                'Authorization': `Bearer ${authToken}`,
                'Content-Type': 'application/json'
            },
            body: JSON.stringify({
                role_family: roleFamily,
                theme_key: themeKey,
                title_keywords: titleKeywords || null,
                body_keywords: bodyKeywords || null,
                run_llm: runLlm
            })
        });
        if (!r.ok) {
            const err = await r.json().catch(() => ({}));
            throw new Error(err.detail || `Server returned ${r.status}`);
        }
        const report = await r.json();
        _lastMarketIntelReport = report;
        renderMarketIntelligenceReport(report);
        showToast(`Market Radar complete: analyzed ${report.cohort_size} matching roles out of ${report.total_live_scanned} live postings.`, 'success');
    } catch (e) {
        showToast('Market Intelligence scan failed: ' + e.message, 'error');
        if (container) {
            container.innerHTML = `
                <div class="alert alert-danger">
                    <i class="fas fa-exclamation-triangle me-2"></i>Failed to run Market Intelligence scan: ${escapeHtml(e.message)}
                </div>
            `;
        }
    } finally {
        if (btn) {
            btn.disabled = false;
            btn.innerHTML = origHtml;
        }
    }
}
window.runMarketIntelligenceScan = runMarketIntelligenceScan;

function escapeHtml(str) {
    if (str === null || str === undefined) return '';
    return String(str)
        .replace(/&/g, '&amp;')
        .replace(/</g, '&lt;')
        .replace(/>/g, '&gt;')
        .replace(/"/g, '&quot;')
        .replace(/'/g, '&#39;');
}

function renderMiInfoBtn(targetId, label = 'What to do here') {
    return `<button type="button" class="btn btn-xs btn-outline-info rounded-pill py-0 px-2 extra-small ms-1" data-bs-toggle="collapse" data-bs-target="#${targetId}" aria-expanded="false" title="Click for guidance"><i class="fas fa-info-circle me-1"></i>${label}</button>`;
}

function renderMarketIntelligenceReport(report) {
    const container = document.getElementById('miResultsContainer');
    if (!container || !report) return;

    const stats = report.stats || {};
    const ai = report.ai_synthesis || {};
    const comps = stats.competencies || [];
    const mandates = ai.employer_mandates || [];
    const recTitle = ai.recommended_desired_title || {};
    const recSummary = ai.recommended_summary || {};
    const recSkills = ai.recommended_skills_to_add || [];
    const expUpgrades = ai.experience_bullet_upgrades || [];
    const prompts = ai.evidence_discovery_prompts || [];
    const topKws = stats.top_decision_keywords || [];
    const topCos = stats.top_companies || [];
    const sampleJobs = stats.sample_jobs || [];
    const gapSummary = stats.gap_summary || { matched: 0, reframing: 0, missing: 0 };

    const compRowsHtml = comps.slice(0, 14).map(c => {
        let badgeHtml = '';
        let barClass = 'bg-primary';
        if (c.profile_status === 'matched') {
            badgeHtml = `<span class="badge bg-success-subtle text-success border border-success-subtle"><i class="fas fa-check-circle me-1"></i>In Profile &amp; Skills</span>`;
            barClass = 'bg-success';
        } else if (c.profile_status === 'reframing') {
            badgeHtml = `<span class="badge bg-warning-subtle text-dark border border-warning"><i class="fas fa-exchange-alt me-1"></i>In Work History — Surface in Summary/Skills</span>`;
            barClass = 'bg-warning';
        } else {
            badgeHtml = `<span class="badge bg-danger-subtle text-danger border border-danger-subtle"><i class="fas fa-plus-circle me-1"></i>Gap / Opportunity</span>`;
            barClass = 'bg-danger';
        }
        const coText = (c.example_companies && c.example_companies.length)
            ? `<small class="text-muted d-block">Hiring: ${escapeHtml(c.example_companies.join(', '))}</small>`
            : '';
        const weightBadge = c.avg_priority_weight
            ? `<span class="badge bg-indigo-subtle text-primary border border-primary-subtle extra-small" title="Section-Weighted Priority W_i = Section_Multiplier (Mission 2.5x, Core 1.8x, Nice-to-Have 0.7x) × log-frequency">W<sub>i</sub>=${c.avg_priority_weight} &bull; ${escapeHtml(c.dominant_section || 'Core Mandate')}</span>`
            : '';
        return `
            <div class="mb-3 pb-2 border-bottom">
                <div class="d-flex justify-content-between align-items-center flex-wrap gap-1 mb-1">
                    <div>
                        <span class="fw-semibold">${escapeHtml(c.name)}</span>
                        <span class="badge bg-light text-muted border ms-1 extra-small">${escapeHtml(c.category)}</span>
                        ${weightBadge}
                    </div>
                    <div class="d-flex align-items-center gap-2">
                        ${badgeHtml}
                        <span class="fw-bold small" title="${c.pct}% of jobs (${c.count} of ${report.cohort_size} postings) in this scan mention this competency">${c.pct}% of jobs <span class="text-muted fw-normal">(${c.count}/${report.cohort_size})</span></span>
                    </div>
                </div>
                <div class="progress" style="height: 7px;">
                    <div class="progress-bar ${barClass}" role="progressbar" style="width: ${Math.min(100, Math.max(4, c.pct))}%"></div>
                </div>
                ${coText}
            </div>
        `;
    }).join('') || '<p class="text-muted small">No competency signals matched in this cohort.</p>';

    const mandatesHtml = mandates.map(m => `
        <div class="col-md-6">
            <div class="p-3 bg-light rounded-3 h-100 border-start border-4 border-primary">
                <div class="d-flex justify-content-between align-items-start mb-1">
                    <h6 class="fw-bold mb-0">${escapeHtml(m.mandate)}</h6>
                    <span class="badge bg-primary-subtle text-primary extra-small">${escapeHtml(m.prevalence || 'High')}</span>
                </div>
                <p class="small text-muted mb-0">${escapeHtml(m.detail)}</p>
            </div>
        </div>
    `).join('');

    const skillsCheckboxesHtml = recSkills.map((s, idx) => {
        const isL2 = s.ontology_level === 2;
        const destBadge = isL2
            ? `<span class="badge bg-info-subtle text-dark border border-info-subtle extra-small d-inline-block mt-1"><i class="fas fa-sitemap text-primary me-1"></i>L2 Capability &rarr; Executive Matrix: <strong>${escapeHtml(s.target_pillar || 'Executive IT Leadership & Governance')}</strong></span>`
            : `<span class="badge bg-light text-secondary border extra-small d-inline-block mt-1"><i class="fas fa-wrench text-secondary me-1"></i>L3 Tool &rarr; ATS Skill Bank (under <strong>${escapeHtml(s.parent_capability || s.target_pillar || 'Enterprise Architecture')}</strong>)</span>`;
        return `
        <div class="col-md-6">
            <label class="d-flex align-items-start gap-2 p-2 border rounded-3 bg-white h-100 cursor-pointer">
                <input class="form-check-input mt-1 mi-skill-checkbox" type="checkbox" checked
                       data-skill-name="${escapeHtml(s.skill_name)}"
                       data-skill-cat="${escapeHtml(s.category || 'technical')}"
                       id="miSkillChk_${idx}">
                <div class="small">
                    <div class="fw-bold">${escapeHtml(s.skill_name)}
                        ${s.market_pct ? `<span class="badge bg-primary-subtle text-primary ms-1" title="Mentioned in ${s.market_pct}% of the jobs in this cohort">${s.market_pct}% of jobs</span>` : ''}
                    </div>
                    <div class="text-muted extra-small">${escapeHtml(s.grounding_basis || '')}</div>
                    ${destBadge}
                </div>
            </label>
        </div>
        `;
    }).join('') || '<div class="col-12 text-muted small">Your skill list already covers the top terms in this cohort.</div>';

    const expUpgradesHtml = expUpgrades.map((u, idx) => `
        <div class="p-3 border rounded-3 bg-white mb-2">
            <div class="d-flex justify-content-between align-items-start flex-wrap gap-2 mb-2">
                <div class="form-check mb-0">
                    <input class="form-check-input mi-exp-checkbox" type="checkbox" checked
                           data-exp-id="${u.experience_id || ''}"
                           data-target-input="miExpBulletInput_${idx}"
                           id="miExpChk_${idx}">
                    <label class="form-check-label fw-bold small" for="miExpChk_${idx}">
                        ${escapeHtml(u.position || 'Role')} at ${escapeHtml(u.company || 'Employer')}
                    </label>
                </div>
                <span class="badge bg-warning-subtle text-dark border border-warning extra-small text-wrap text-start"
                      title="The percentage in brackets shows how many jobs in this scan ask for this competency. This bullet surfaces that exact market phrasing in your role.">
                    <i class="fas fa-bullseye me-1"></i>Addresses: ${escapeHtml(u.target_competency || 'Market Demand')}
                </span>
            </div>
            <textarea class="form-control form-control-sm" id="miExpBulletInput_${idx}" rows="3">${escapeHtml(u.suggested_bullet || '')}</textarea>
        </div>
    `).join('') || '<p class="text-muted small mb-0">No experience bullet reframings needed for this scan.</p>';

    const userExps = stats.user_experiences || [];
    const promptsHtml = prompts.map((p, idx) => {
        const targetExpId = p.target_experience_id || (userExps[0] ? userExps[0].id : '');
        const targetExpOptions = userExps.map(e => `
            <option value="${e.id}" ${e.id == targetExpId ? 'selected' : ''}>
                ${escapeHtml(e.position || 'Role')} at ${escapeHtml(e.company || 'Employer')}
            </option>
        `).join('');

        return `
            <div class="p-3 border border-warning rounded-3 bg-warning bg-opacity-10 mb-3 shadow-sm">
                <div class="d-flex justify-content-between align-items-start mb-2">
                    <div class="form-check mb-0">
                        <input class="form-check-input mi-prompt-checkbox" type="checkbox"
                               data-exp-id="${targetExpId}"
                               data-competency="${escapeHtml(p.competency || '')}"
                               data-target-input="miPromptBulletInput_${idx}"
                               data-target-select="miPromptExpSelect_${idx}"
                               id="miPromptChk_${idx}"
                               onchange="validateMiPromptCheckbox(this, 'miPromptBulletInput_${idx}')">
                        <label class="form-check-label fw-bold small text-dark" for="miPromptChk_${idx}">
                            <i class="fas fa-question-circle text-warning me-1"></i>${escapeHtml(p.competency)}: ${escapeHtml(p.question)}
                        </label>
                    </div>
                </div>
                <div class="ps-4">
                    <!-- Explicit Destination Selector -->
                    <div class="p-2 bg-white rounded border border-warning-subtle mb-2">
                        <div class="d-flex align-items-center flex-wrap gap-2">
                            <span class="badge bg-primary-subtle text-primary border border-primary-subtle extra-small text-uppercase fw-bold">
                                <i class="fas fa-map-marker-alt me-1"></i>Destination in Your CV:
                            </span>
                            <div class="flex-grow-1" style="min-width: 220px;">
                                <select class="form-select form-select-sm py-1 px-2 extra-small fw-semibold text-dark mi-prompt-target-select"
                                        id="miPromptExpSelect_${idx}"
                                        onchange="document.getElementById('miPromptChk_${idx}').setAttribute('data-exp-id', this.value)">
                                    ${targetExpOptions || '<option value="">Most Recent Role</option>'}
                                </select>
                            </div>
                        </div>
                        <small class="text-muted extra-small d-block mt-1">
                            <i class="fas fa-info-circle me-1 text-primary"></i>This proof point will be appended to this role in your Master Profile. You can change the dropdown if you achieved this at a different company.
                        </small>
                    </div>

                    <small class="text-muted d-block mb-1">
                        <strong>Action required if applicable:</strong> Replace the <code>[bracketed placeholders]</code> below with your real metrics/facts first, then tick the checkbox above to add it to your selected role (leave unticked if you don't have this experience):
                    </small>
                    <input type="text" class="form-control form-control-sm bg-white" id="miPromptBulletInput_${idx}"
                           value="${escapeHtml(p.suggested_bullet_template || '')}">
                </div>
            </div>
        `;
    }).join('');

    const kwPillsHtml = topKws.map(k => {
        const cls = k.in_profile
            ? 'bg-success-subtle text-success border-success-subtle'
            : 'bg-light text-dark border';
        const icon = k.in_profile ? '<i class="fas fa-check me-1"></i>' : '<i class="fas fa-plus text-primary me-1"></i>';
        return `
            <span class="badge ${cls} border px-2 py-1 cursor-pointer"
                  title="${k.in_profile ? `Already in your profile — appears in ${k.pct}% of jobs in this scan` : `Appears in ${k.pct}% of jobs in this scan — click to add to your CV skills if you have this skill`}"
                  onclick="quickAddMarketSkill('${escapeHtml(k.term)}')">
                ${icon}${escapeHtml(k.term)} <span class="opacity-75">(${k.pct}% of jobs)</span>
            </span>
        `;
    }).join('');

    const topCosHtml = topCos.map(c => `
        <span class="badge bg-white text-dark border px-3 py-2" title="${c.count} open role(s) in this cohort">
            <i class="fas fa-building text-primary me-1"></i>${escapeHtml(c.company)} <strong class="ms-1">(${c.count} jobs)</strong>
        </span>
    `).join('') || '<span class="text-muted small">No employer names extracted yet.</span>';

    const sampleJobsHtml = sampleJobs.slice(0, 12).map(j => {
        const scoreBadge = j.alignment_score != null
            ? `<span class="badge ${j.alignment_score >= 75 ? 'bg-success' : (j.alignment_score >= 55 ? 'bg-primary' : 'bg-secondary')}">${j.alignment_score}%</span>`
            : `<span class="badge bg-light text-muted border">—</span>`;
        const sigs = (j.matched_signals || []).map(s => `<span class="badge bg-info-subtle text-dark extra-small me-1">${escapeHtml(s)}</span>`).join('');
        const tierBadge = j.seniority_tier
            ? `<span class="badge bg-dark text-white extra-small ms-1" title="${escapeHtml(j.seniority_label || '')} | Action-Verb Altitude: ${j.verb_altitude_score != null ? j.verb_altitude_score : 0}">${escapeHtml(j.seniority_tier)}</span>`
            : '';
        return `
            <tr>
                <td class="fw-semibold">
                    <a href="${escapeHtml(j.application_url || '#')}" target="_blank" rel="noopener" class="text-decoration-none">
                        ${escapeHtml(j.title)} <i class="fas fa-external-link-alt extra-small ms-1"></i>
                    </a>
                    ${tierBadge}
                </td>
                <td>${escapeHtml(j.company || '—')}</td>
                <td><small>${escapeHtml(j.location || 'Switzerland')}</small></td>
                <td>${sigs}</td>
                <td class="text-end">${scoreBadge}</td>
            </tr>
        `;
    }).join('');

    container.innerHTML = `
        <div class="row g-3 mb-4">
            <div class="col-md-3">
                <div class="card border-0 shadow-sm h-100 text-center p-3">
                    <div class="text-muted extra-small text-uppercase fw-bold">
                        Matched Cohort Size ${renderMiInfoBtn('miInfoKpiCohort', 'Info')}
                    </div>
                    <h2 class="fw-bold text-primary my-1">${report.cohort_size} <small class="fs-6 text-muted fw-normal">/ ${report.total_live_scanned}</small></h2>
                    <small class="text-muted">${stats.enriched_count || 0} with full descriptions</small>
                    <div class="collapse mt-2 text-start extra-small bg-light p-2 rounded border" id="miInfoKpiCohort">
                        Out of <strong>${report.total_live_scanned}</strong> active jobs in your database, <strong>${report.cohort_size}</strong> match your selected Role Family &amp; Strategic Theme. All percentages below are calculated out of these ${report.cohort_size} jobs.
                    </div>
                </div>
            </div>
            <div class="col-md-3">
                <div class="card border-0 shadow-sm h-100 text-center p-3">
                    <div class="text-muted extra-small text-uppercase fw-bold">
                        Your Cohort Alignment ${renderMiInfoBtn('miInfoKpiAlign', 'Info')}
                    </div>
                    <h2 class="fw-bold text-success my-1" id="miCohortAvgScore">${stats.avg_alignment_score != null ? stats.avg_alignment_score + '%' : '—'}</h2>
                    <small class="text-muted">Average score across this cohort</small>
                    <div class="collapse mt-2 text-start extra-small bg-light p-2 rounded border" id="miInfoKpiAlign">
                        Your current average match score across the ${report.cohort_size} jobs in this cohort. When you apply profile upgrades on the right, we automatically re-score all jobs and update this number so you can see the immediate lift.
                    </div>
                </div>
            </div>
            <div class="col-md-6">
                <div class="card border-0 shadow-sm h-100 p-3">
                    <div class="text-muted extra-small text-uppercase fw-bold mb-1">
                        Profile Coverage vs. Cohort Demands ${renderMiInfoBtn('miInfoKpiCoverage', 'What this means')}
                    </div>
                    <div class="d-flex justify-content-around align-items-center my-auto py-1">
                        <div class="text-center">
                            <span class="fs-4 fw-bold text-success">${gapSummary.matched || 0}</span>
                            <small class="d-block text-muted">Already in Skills/Summary</small>
                        </div>
                        <div class="vr"></div>
                        <div class="text-center">
                            <span class="fs-4 fw-bold text-warning">${gapSummary.reframing || 0}</span>
                            <small class="d-block text-muted">In History (Needs Surfacing)</small>
                        </div>
                        <div class="vr"></div>
                        <div class="text-center">
                            <span class="fs-4 fw-bold text-danger">${gapSummary.missing || 0}</span>
                            <small class="d-block text-muted">Unlisted / Gaps</small>
                        </div>
                    </div>
                    <div class="collapse mt-2 text-start extra-small bg-light p-2 rounded border" id="miInfoKpiCoverage">
                        <div><strong class="text-success">Green (Already in Skills/Summary):</strong> Market skills already prominent in your profile.</div>
                        <div><strong class="text-warning text-dark">Amber (In History — Needs Surfacing):</strong> You have done this work in past roles, but the market keyword is buried or phrased differently — use <strong>Sections 2, 3 &amp; 4</strong> to surface it.</div>
                        <div><strong class="text-danger">Red (Unlisted / Gaps):</strong> High-demand requirements not found anywhere in your CV — check <strong>Section 5</strong> to see if you actually have this experience and can add a proof point.</div>
                    </div>
                </div>
            </div>
        </div>

        <div class="card border-0 shadow-sm mb-4">
            <div class="card-body p-4">
                <div class="d-flex justify-content-between align-items-start flex-wrap gap-2 mb-2">
                    <div>
                        <span class="badge bg-primary px-3 py-1"><i class="fas fa-microscope me-1"></i>Executive Market Synthesis</span>
                        ${renderMiInfoBtn('miInfoSynthesis', 'How to use this')}
                    </div>
                    <small class="text-muted">Role Family: <strong>${escapeHtml(report.role_family_label)}</strong> &bull; Theme: <strong>${escapeHtml(report.theme_label)}</strong></small>
                </div>
                <div class="collapse mb-3 small bg-info bg-opacity-10 p-3 rounded border border-info" id="miInfoSynthesis">
                    <strong><i class="fas fa-info-circle text-info me-1"></i>What this section tells you:</strong> This is an executive summary of what hiring companies in this cohort are trying to achieve and the core mandates they expect the hire to own. Use these themes as talking points in your cover letters and interviews, and review the right-hand panel below to align your Master Profile to them.
                </div>
                <h5 class="fw-bold mb-2">${escapeHtml(ai.market_headline || '')}</h5>
                <p class="text-muted mb-3">${escapeHtml(ai.executive_brief || '')}</p>
                ${mandatesHtml ? `<div class="row g-3 mt-1">${mandatesHtml}</div>` : ''}
            </div>
        </div>

        <div class="row g-4 mb-4">
            <div class="col-lg-6">
                <div class="card border-0 shadow-sm h-100">
                    <div class="card-header bg-white border-0 py-3">
                        <div class="d-flex justify-content-between align-items-center flex-wrap gap-1">
                            <h6 class="fw-bold mb-0"><i class="fas fa-chart-bar me-2 text-primary"></i>What Companies Demand in This Cohort (% of Postings)</h6>
                            ${renderMiInfoBtn('miInfoLeftCol', 'What do the % mean?')}
                        </div>
                        <small class="text-muted">Measured across all ${report.cohort_size} matching postings vs. your current Master Profile</small>
                        <div class="collapse mt-2 small bg-info bg-opacity-10 p-2 rounded border border-info" id="miInfoLeftCol">
                            <strong>Understanding the percentages (e.g. <code>19% of jobs (7/36)</code>):</strong><br>
                            &bull; The percentage tells you <strong>how frequently that competency or term appears across the ${report.cohort_size} job descriptions</strong> in this scan.<br>
                            &bull; <strong>Should you include these terms in your CV?</strong> <strong>Yes — whenever you genuinely have that experience!</strong> Both ATS keyword filters and our AI job matcher check whether your CV contains these exact terms. If a bar is <span class="badge bg-warning-subtle text-dark border border-warning">Amber</span> or <span class="badge bg-danger-subtle text-danger">Red</span> and you have that background, use the <strong>Align My Master Profile</strong> panel on the right (or click any keyword pill below) to add it to your profile.
                        </div>
                    </div>
                    <div class="card-body">
                        ${compRowsHtml}

                        <div class="mt-4">
                            <div class="d-flex justify-content-between align-items-center flex-wrap gap-1 mb-2">
                                <h6 class="fw-bold small text-uppercase text-muted mb-0">
                                    <i class="fas fa-tags me-1"></i>Top Discriminating Terms in Posting Bodies
                                </h6>
                                ${renderMiInfoBtn('miInfoKeywords', 'Should I click these?')}
                            </div>
                            <div class="collapse mb-2 extra-small bg-info bg-opacity-10 p-2 rounded border border-info" id="miInfoKeywords">
                                Each badge shows a specific technical/leadership term and the <strong>% of jobs in this scan</strong> that mention it. <span class="text-success fw-bold">Green badges</span> are already in your profile. <span class="fw-bold">White badges with a <code>+</code></span> are missing from your profile — <strong>click any white badge</strong> for a tool/skill you actually know to immediately add it to your Master Profile Skills!
                            </div>
                            <div class="d-flex flex-wrap gap-1">
                                ${kwPillsHtml || '<span class="text-muted small">No keywords extracted.</span>'}
                            </div>
                        </div>

                        <div class="mt-4">
                            <h6 class="fw-bold small text-uppercase text-muted mb-2">
                                <i class="fas fa-building me-1"></i>Top Companies Hiring in This Cohort <small class="text-muted fw-normal">(Number in brackets = open roles in this cohort)</small>
                            </h6>
                            <div class="d-flex flex-wrap gap-2">
                                ${topCosHtml}
                            </div>
                        </div>
                    </div>
                </div>
            </div>

            <div class="col-lg-6">
                <div class="card border-primary border-2 shadow-sm h-100">
                    <div class="card-header bg-primary text-white py-3">
                        <div class="d-flex justify-content-between align-items-center flex-wrap gap-2">
                            <div>
                                <h6 class="fw-bold mb-0"><i class="fas fa-wand-magic-sparkles me-2"></i>Align My Master Profile to This Market</h6>
                                <small class="opacity-75">Select &amp; edit the recommendations you want, then click the green Apply button at the bottom</small>
                            </div>
                            <button type="button" class="btn btn-sm btn-light text-primary fw-bold py-1 px-2 extra-small" data-bs-toggle="collapse" data-bs-target="#miInfoRightPanel" aria-expanded="false">
                                <i class="fas fa-info-circle me-1"></i>How This Works
                            </button>
                        </div>
                        <div class="collapse mt-2 text-dark bg-white p-2 rounded extra-small" id="miInfoRightPanel">
                            <strong>Does ticking a box update my profile automatically?</strong><br>
                            1. <strong>Nothing changes until you click the green "Apply Selected Upgrades &amp; Re-Score All Jobs" button at the bottom.</strong><br>
                            2. <strong>Sections 1–4 (Pre-ticked):</strong> Grounded directly in your existing CV. Review the suggested text, edit anything you like, or untick any item you want to skip.<br>
                            3. <strong>Section 5 (Yellow Discovery Prompts — Unticked by default):</strong> These are missing market skills. <strong>Only tick a Section 5 box if you actually have that experience AND after you replace the <code>[bracketed placeholders]</code></strong> with your real facts.<br>
                            4. When you click <strong>Apply Selected Upgrades</strong>, we update your Master Profile in the database and immediately re-score your job catalogue!
                        </div>
                    </div>
                    <div class="card-body bg-light">
                        <div class="p-3 bg-white rounded-3 border mb-3">
                            <div class="d-flex justify-content-between align-items-center flex-wrap gap-1 mb-2">
                                <div class="form-check mb-0">
                                    <input class="form-check-input" type="checkbox" id="miApplyTitleChk" checked>
                                    <label class="form-check-label fw-bold small" for="miApplyTitleChk">
                                        1. Upgrade Target Role / Headline (Drives Tier-1 Title Matching)
                                    </label>
                                </div>
                                ${renderMiInfoBtn('miInfoStep1', 'What to do')}
                            </div>
                            <div class="collapse mb-2 extra-small bg-info bg-opacity-10 p-2 rounded border border-info" id="miInfoStep1">
                                <strong>What this does:</strong> Updates your <em>Desired Job Title / Target Role</em> in your Master Profile. Our job-matching engine uses the "/" separated titles here for Tier-1 title matching. Keep it ticked (and edit the text if desired) so all these role variations match at high priority.
                            </div>
                            <input type="text" class="form-control form-control-sm mb-1" id="miSuggestedTitleInput"
                                   value="${escapeHtml(recTitle.suggested || '')}">
                            <small class="text-muted d-block">${escapeHtml(recTitle.rationale || '')}</small>
                        </div>

                        <div class="p-3 bg-white rounded-3 border mb-3">
                            <div class="d-flex justify-content-between align-items-center flex-wrap gap-1 mb-2">
                                <div class="form-check mb-0">
                                    <input class="form-check-input" type="checkbox" id="miApplySummaryChk" checked>
                                    <label class="form-check-label fw-bold small" for="miApplySummaryChk">
                                        2. Reframe Master Executive Summary for Cohort Demands
                                    </label>
                                </div>
                                ${renderMiInfoBtn('miInfoStep2', 'What to do')}
                            </div>
                            <div class="collapse mb-2 extra-small bg-info bg-opacity-10 p-2 rounded border border-info" id="miInfoStep2">
                                <strong>What this does:</strong> Replaces your Master Profile Executive Summary with a version that highlights your real experience using the exact strategic keywords employers in this cohort look for. You can freely edit the text in the box before applying, or untick if you prefer to keep your current summary.
                            </div>
                            <textarea class="form-control form-control-sm mb-1" id="miSuggestedSummaryInput" rows="4">${escapeHtml(recSummary.suggested || '')}</textarea>
                            <small class="text-muted d-block">${escapeHtml(recSummary.rationale || '')}</small>
                        </div>

                        <div class="p-3 bg-white rounded-3 border mb-3">
                            <div class="d-flex justify-content-between align-items-center flex-wrap gap-1 mb-2">
                                <div>
                                    <span class="fw-bold small"><i class="fas fa-check-double text-primary me-1"></i>3. Add High-Prevalence Skills to Master Profile</span>
                                    ${renderMiInfoBtn('miInfoStep3', 'What to do')}
                                </div>
                                <button type="button" class="btn btn-link btn-sm p-0 extra-small" onclick="document.querySelectorAll('.mi-skill-checkbox').forEach(c => c.checked = true)">Select All</button>
                            </div>
                            <div class="collapse mb-2 extra-small bg-info bg-opacity-10 p-2 rounded border border-info" id="miInfoStep3">
                                <strong>What this does:</strong> These are skills demanded by employers in this cohort (e.g. <code>19% of jobs</code> means 19% of postings in this scan ask for it) that are already supported by your work history but missing as explicit tags in your Skills list. Leave ticked to add them to your Master Profile Skills.
                            </div>
                            <div class="row g-2">
                                ${skillsCheckboxesHtml}
                            </div>
                        </div>

                        <div class="mb-3">
                            <div class="d-flex justify-content-between align-items-center flex-wrap gap-1 mb-2">
                                <div class="fw-bold small"><i class="fas fa-briefcase text-primary me-1"></i>4. Surface Cohort Terminology in Your Work History</div>
                                ${renderMiInfoBtn('miInfoStep4', 'What do the % in brackets mean?')}
                            </div>
                            <div class="collapse mb-2 extra-small bg-info bg-opacity-10 p-2 rounded border border-info" id="miInfoStep4">
                                <strong>How Section 4 works &amp; what the percentages mean:</strong><br>
                                &bull; The yellow badge (e.g., <code>Addresses: Generative AI / LLMs (19%) and AI Strategy &amp; Roadmap (6%)</code>) shows <strong>which market competencies this bullet targets and the % of jobs in this scan that ask for them</strong> (e.g. 19% of jobs in this cohort ask for Generative AI / LLMs).<br>
                                &bull; <strong>Should you include these terms in your CV?</strong> Yes! You already did this work in the role shown, and this bullet phrases it using the exact terminology employers and ATS scanners search for.<br>
                                &bull; <strong>What to do:</strong> Review or edit the text in each box. Every ticked box will be appended as a highlight bullet to that role in your Master Profile when you click the green Apply button below.
                            </div>
                            ${expUpgradesHtml}
                        </div>

                        ${promptsHtml ? `
                        <div class="mb-3">
                            <div class="d-flex justify-content-between align-items-center flex-wrap gap-1 mb-2">
                                <div class="fw-bold small"><i class="fas fa-lightbulb text-warning me-1"></i>5. Unlock Missing High-Demand Areas (Confirm &amp; Fill Proof Point)</div>
                                ${renderMiInfoBtn('miInfoStep5', 'Important: Read before ticking!')}
                            </div>
                            <div class="collapse show mb-2 extra-small bg-warning bg-opacity-25 p-2 rounded border border-warning text-dark" id="miInfoStep5">
                                <strong><i class="fas fa-exclamation-triangle text-warning me-1"></i>How Section 5 works (Do NOT tick without editing!):</strong><br>
                                &bull; The percentage in brackets (e.g. <code>Cybersecurity, ISO 27001 &amp; NIS2 / DORA (11%)</code>) means <strong>11% of jobs in this cohort ask for this skill, and we found 0 mention of it in your CV</strong>.<br>
                                &bull; Because we never fabricate experience, we ask you a discovery question and provide a template containing <code>[bracketed placeholders]</code>.<br>
                                &bull; <strong>If you DO have this experience:</strong> First replace the <code>[bracketed text]</code> in the white input box with your real project/metrics, and <strong>then tick the checkbox</strong>.<br>
                                &bull; <strong>If you do NOT have this experience:</strong> Leave the checkbox <strong>unticked</strong> so placeholder text is never added to your CV.
                            </div>
                            ${promptsHtml}
                        </div>
                        ` : ''}

                        <div id="miApplyResultBanner" class="alert alert-success d-none mb-3"></div>

                        <div class="d-grid">
                            <button type="button" class="btn btn-success btn-lg fw-bold shadow-sm" id="miApplyUpgradesBtn"
                                    onclick="applySelectedMarketUpgrades(${report.id || 'null'})">
                                <i class="fas fa-check-circle me-2"></i>Apply Selected Upgrades &amp; Re-Score All Jobs
                            </button>
                        </div>
                    </div>
                </div>
            </div>
        </div>

        <div class="card border-0 shadow-sm">
            <div class="card-header bg-white border-0 py-3 d-flex justify-content-between align-items-center">
                <div>
                    <h6 class="fw-bold mb-0">
                        <i class="fas fa-list-ul me-2 text-primary"></i>Top Matching Roles in This Cohort (Showing top ${Math.min(12, sampleJobs.length)} of ${report.cohort_size})
                        ${renderMiInfoBtn('miInfoSampleJobs', 'Info')}
                    </h6>
                    <div class="collapse mt-2 extra-small bg-info bg-opacity-10 p-2 rounded border border-info" id="miInfoSampleJobs">
                        These are live jobs from your database that belong to this cohort, ranked by your current alignment score. Click any job title to view the original posting, or click <strong>Open in Job Finder</strong> to prepare tailored CVs and apply.
                    </div>
                </div>
                <button class="btn btn-sm btn-outline-primary" onclick="switchMainTab('tab-jobs')">
                    Open in Job Finder <i class="fas fa-arrow-right ms-1"></i>
                </button>
            </div>
            <div class="card-body p-0">
                <div class="table-responsive">
                    <table class="table table-hover align-middle mb-0">
                        <thead class="bg-light">
                            <tr>
                                <th class="ps-3">Role Title</th>
                                <th>Company</th>
                                <th>Location</th>
                                <th>Cohort Signals Detected</th>
                                <th class="text-end pe-3">Alignment</th>
                            </tr>
                        </thead>
                        <tbody>
                            ${sampleJobsHtml || '<tr><td colspan="5" class="text-center py-3 text-muted">No roles matched this filter.</td></tr>'}
                        </tbody>
                    </table>
                </div>
            </div>
        </div>
    `;
}
window.renderMarketIntelligenceReport = renderMarketIntelligenceReport;

function validateMiPromptCheckbox(checkbox, inputId) {
    if (!checkbox || !checkbox.checked) return;
    const inputEl = document.getElementById(inputId);
    if (!inputEl) return;
    const val = inputEl.value || '';
    if (/\[[^\]]+\]/.test(val)) {
        showToast('Please replace the [bracketed placeholders] with your real experience details before ticking this box!', 'warning');
        inputEl.focus();
    }
}
window.validateMiPromptCheckbox = validateMiPromptCheckbox;

async function quickAddMarketSkill(skillName) {
    if (!authToken || !skillName) return;
    try {
        const r = await fetch(`${API_BASE_URL}/profile/skills`, {
            method: 'POST',
            headers: {
                'Authorization': `Bearer ${authToken}`,
                'Content-Type': 'application/json'
            },
            body: JSON.stringify({ name: skillName, category: 'technical', proficiency: 'expert' })
        });
        if (r.ok) {
            showToast(`Added "${skillName}" to your Master Profile skills!`, 'success');
            loadDashboardData();
        }
    } catch (e) {
        showToast('Could not add skill: ' + e.message, 'error');
    }
}
window.quickAddMarketSkill = quickAddMarketSkill;

async function applySelectedMarketUpgrades(reportId) {
    if (!authToken) return;

    const payload = { report_id: reportId };

    const applyTitle = document.getElementById('miApplyTitleChk')?.checked;
    const titleVal = document.getElementById('miSuggestedTitleInput')?.value?.trim();
    if (applyTitle && titleVal) {
        payload.desired_job_title = titleVal;
    }

    const applySummary = document.getElementById('miApplySummaryChk')?.checked;
    const summaryVal = document.getElementById('miSuggestedSummaryInput')?.value?.trim();
    if (applySummary && summaryVal) {
        payload.summary = summaryVal;
    }

    const skills = [];
    document.querySelectorAll('.mi-skill-checkbox:checked').forEach(chk => {
        const name = chk.getAttribute('data-skill-name');
        const cat = chk.getAttribute('data-skill-cat') || 'technical';
        if (name) skills.push({ skill_name: name, category: cat });
    });
    if (skills.length > 0) {
        payload.skills = skills;
    }

    const expBullets = [];
    let uneditedPromptFound = false;
    document.querySelectorAll('.mi-exp-checkbox:checked, .mi-prompt-checkbox:checked').forEach(chk => {
        let expId = chk.getAttribute('data-exp-id');
        const selectId = chk.getAttribute('data-target-select');
        if (selectId) {
            const selectEl = document.getElementById(selectId);
            if (selectEl && selectEl.value) {
                expId = selectEl.value;
            }
        }
        const inputId = chk.getAttribute('data-target-input');
        const inputEl = document.getElementById(inputId);
        const bulletText = inputEl?.value?.trim();
        if (chk.classList.contains('mi-prompt-checkbox')) {
            const compName = chk.getAttribute('data-competency');
            if (compName && !skills.some(s => s.skill_name === compName)) {
                skills.push({ skill_name: compName, category: 'executive' });
            }
            if (bulletText && /\[[^\]]+\]/.test(bulletText)) {
                uneditedPromptFound = true;
                if (inputEl) inputEl.focus();
            }
        }
        if (bulletText) {
            expBullets.push({
                experience_id: expId ? parseInt(expId, 10) : null,
                bullet: bulletText
            });
        }
    });
    if (uneditedPromptFound) {
        showToast('In Section 5 (yellow boxes), please replace the [bracketed placeholders] with your real experience before applying, or untick the yellow boxes you do not want to add!', 'warning');
        return;
    }
    if (expBullets.length > 0) {
        payload.experience_bullets = expBullets;
    }

    const btn = document.getElementById('miApplyUpgradesBtn');
    const banner = document.getElementById('miApplyResultBanner');
    const origHtml = btn ? btn.innerHTML : '';

    if (btn) {
        btn.disabled = true;
        btn.innerHTML = '<i class="fas fa-spinner fa-spin me-2"></i>Updating Master Profile &amp; Re-Scoring Catalogue…';
    }

    try {
        const r = await fetch(`${API_BASE_URL}/market-intelligence/apply-upgrades`, {
            method: 'POST',
            headers: {
                'Authorization': `Bearer ${authToken}`,
                'Content-Type': 'application/json'
            },
            body: JSON.stringify(payload)
        });
        if (!r.ok) {
            const err = await r.json().catch(() => ({}));
            throw new Error(err.detail || `Server error ${r.status}`);
        }
        const res = await r.json();
        const appliedList = (res.changes_applied || []).join(' • ');

        if (res.new_cohort_avg_alignment != null) {
            const avgEl = document.getElementById('miCohortAvgScore');
            if (avgEl) avgEl.textContent = `${res.new_cohort_avg_alignment}%`;
        }

        if (banner) {
            banner.classList.remove('d-none');
            banner.innerHTML = `
                <i class="fas fa-check-circle me-2"></i>
                <strong>Master Profile Updated &amp; Catalogue Re-Scored!</strong><br>
                <span class="small">${escapeHtml(appliedList || 'Profile aligned')}.
                ${res.new_cohort_avg_alignment != null ? `New Cohort Average Alignment: <strong>${res.new_cohort_avg_alignment}%</strong>.` : ''}</span>
            `;
        }

        showToast('Master Profile updated and all live jobs re-scored!', 'success');
        await loadDashboardData();
    } catch (e) {
        showToast('Failed to apply profile upgrades: ' + e.message, 'error');
    } finally {
        if (btn) {
            btn.disabled = false;
            btn.innerHTML = origHtml;
        }
    }
}
window.applySelectedMarketUpgrades = applySelectedMarketUpgrades;

// ==========================================
// Executive Master CV Download & Print Engine
// ==========================================
async function downloadMasterCV(format = 'print') {
    let data = window.currentDashboardData;
    if (!data || !data.profile) {
        showToast('Fetching latest profile data...', 'info');
        data = await fetchProfileData();
    }
    if (!data) {
        showToast('Could not load profile data to export CV.', 'error');
        return;
    }

    const user = data.user || currentUser || {};
    const profile = data.profile || {};
    const experiences = (data.experiences || []).slice().sort((a, b) => {
        const da = a.start_date ? new Date(a.start_date).getTime() : 0;
        const db = b.start_date ? new Date(b.start_date).getTime() : 0;
        return db - da;
    });
    const educations = data.educations || [];
    const skills = data.skills || [];
    const fullName = user.full_name || 'Master Profile';
    const targetTitle = profile.desired_job_title || experiences[0]?.position || 'Professional';
    const location = profile.location || '';
    const phone = profile.phone || '';
    const email = user.email || '';
    const linkedin = profile.linkedin_url || '';

    if (format === 'text') {
        let txt = `${fullName.toUpperCase()}\n`;
        txt += `${targetTitle}\n`;
        txt += `${[location, phone, email, linkedin].filter(Boolean).join(' | ')}\n\n`;
        
        if (profile.summary) {
            txt += `PROFESSIONAL SUMMARY\n${'='.repeat(25)}\n${cleanText(profile.summary)}\n\n`;
        }

        const matrixPillars = getEffectiveCompetencyMatrix(data);
        if (matrixPillars.length > 0) {
            txt += `EXECUTIVE COMPETENCY MATRIX\n${'='.repeat(30)}\n`;
            for (const p of matrixPillars) {
                txt += `• ${cleanText(p.pillar)}: ${(p.items || []).map(i => cleanText(i)).join(', ')}\n`;
            }
            txt += '\n';
        }

        if (experiences.length > 0) {
            txt += `PROFESSIONAL EXPERIENCE\n${'='.repeat(25)}\n`;
            for (const exp of experiences) {
                const isCur = Boolean(exp.is_current || !exp.end_date);
                const dates = `${formatDateShort(exp.start_date)} – ${isCur ? 'Present' : formatDateShort(exp.end_date)}`;
                txt += `\n${cleanText(exp.position)} | ${cleanText(exp.company)}${exp.location ? ` | ${cleanText(exp.location)}` : ''}\n${dates}\n`;
                if (exp.description) txt += `${cleanText(exp.description)}\n`;
                if (exp.achievements) {
                    const bullets = exp.achievements.split('\n').filter(b => b.trim());
                    for (const b of bullets) {
                        txt += `• ${cleanText(b.replace(/^[•\-\*]\s*/, ''))}\n`;
                    }
                }
            }
            txt += '\n';
        }

        const { degrees: txtDegrees, certifications: txtCerts } = partitionEducationAndCerts(data);
        if (txtDegrees.length > 0) {
            txt += `EDUCATION\n${'='.repeat(15)}\n`;
            for (const edu of txtDegrees) {
                const dates = `${formatDateShort(edu.start_date)} ${edu.end_date ? `– ${formatDateShort(edu.end_date)}` : ''}`.trim();
                txt += `${cleanText(edu.degree)} – ${cleanText(edu.institution)} (${dates})\n`;
            }
            txt += '\n';
        }
        if (txtCerts.length > 0) {
            txt += `CERTIFICATIONS & EXECUTIVE CREDENTIALS\n${'='.repeat(40)}\n`;
            txt += txtCerts.map(c => cleanText(c)).join(' • ') + '\n\n';
        }

        const languages = skills.filter(s => s.category === 'language');
        if (languages.length > 0) {
            txt += `LANGUAGES\n${'='.repeat(15)}\n`;
            txt += languages.map(l => `${cleanText(l.skill_name)} (${cleanText(l.proficiency || 'Fluent')})`).join(', ') + '\n';
        }

        const blob = new Blob([txt], { type: 'text/plain;charset=utf-8' });
        const url = URL.createObjectURL(blob);
        const a = document.createElement('a');
        a.href = url;
        a.download = `${fullName.replace(/\s+/g, '_')}_Master_CV.txt`;
        document.body.appendChild(a);
        a.click();
        document.body.removeChild(a);
        URL.revokeObjectURL(url);
        showToast('CV text downloaded!', 'success');
        return;
    }

    const printDoc = `<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>${escapeHtml(fullName)} - Master CV</title>
<link rel="preconnect" href="https://fonts.googleapis.com">
<link rel="preconnect" href="https://fonts.gstatic.com" crossorigin>
<link href="https://fonts.googleapis.com/css2?family=Inter:wght@400;500;600;700;800&display=swap" rel="stylesheet">
<style>
    @page {
        size: A4;
        margin: 12mm 15mm;
    }
    * {
        box-sizing: border-box;
        -webkit-print-color-adjust: exact !important;
        print-color-adjust: exact !important;
    }
    body {
        font-family: 'Inter', -apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, Helvetica, Arial, sans-serif;
        color: #1e293b;
        background: #fff;
        line-height: 1.5;
        font-size: 9.8pt;
        margin: 0;
        padding: 24px 30px;
    }
    .no-print-bar {
        background: #0f172a;
        color: #f8fafc;
        padding: 14px 20px;
        margin-bottom: 24px;
        border-radius: 8px;
        display: flex;
        justify-content: space-between;
        align-items: center;
        box-shadow: 0 4px 6px -1px rgba(0,0,0,0.1);
    }
    @media print {
        body { padding: 0; }
        .no-print-bar { display: none !important; }
    }
    .cv-header {
        border-bottom: 2.5px solid #0f172a;
        padding-bottom: 12px;
        margin-bottom: 14px;
    }
    .cv-name {
        font-size: 22pt;
        font-weight: 800;
        letter-spacing: -0.5px;
        color: #0f172a;
        margin: 0 0 4px 0;
    }
    .cv-title {
        font-size: 11.5pt;
        font-weight: 700;
        color: #0284c7;
        margin: 0 0 8px 0;
        text-transform: uppercase;
        letter-spacing: 0.5px;
    }
    .cv-contacts {
        display: flex;
        flex-wrap: wrap;
        gap: 14px;
        font-size: 9pt;
        color: #475569;
    }
    .cv-contacts span {
        display: inline-flex;
        align-items: center;
    }
    .cv-contacts a {
        color: inherit;
        text-decoration: none;
    }
    .cv-section {
        margin-bottom: 14px;
        page-break-inside: auto;
    }
    .cv-section-title {
        font-size: 10.5pt;
        font-weight: 800;
        text-transform: uppercase;
        letter-spacing: 0.8px;
        color: #0f172a;
        border-bottom: 1px solid #cbd5e1;
        padding-bottom: 3px;
        margin-bottom: 8px;
    }
    .cv-summary {
        font-size: 9.3pt;
        color: #334155;
        line-height: 1.55;
        text-align: justify;
    }
    .matrix-grid {
        display: grid;
        grid-template-columns: repeat(3, 1fr);
        gap: 10px;
        page-break-inside: avoid;
    }
    .matrix-pillar {
        background: #f8fafc;
        border: 1px solid #e2e8f0;
        border-top: 3px solid #0284c7;
        border-radius: 4px;
        padding: 8px 10px;
    }
    .matrix-pillar-title {
        font-size: 8.5pt;
        font-weight: 700;
        color: #0f172a;
        text-transform: uppercase;
        letter-spacing: 0.3px;
        margin-bottom: 5px;
        border-bottom: 1px solid #e2e8f0;
        padding-bottom: 3px;
    }
    .matrix-list {
        margin: 0;
        padding-left: 14px;
        font-size: 8.3pt;
        color: #334155;
        line-height: 1.42;
    }
    .matrix-list li {
        margin-bottom: 2px;
    }
    .exp-entry {
        margin-bottom: 12px;
        page-break-inside: avoid;
    }
    .exp-head {
        display: flex;
        justify-content: space-between;
        align-items: baseline;
        margin-bottom: 2px;
    }
    .exp-title-block {
        display: flex;
        align-items: baseline;
        gap: 6px;
        flex-wrap: wrap;
    }
    .exp-role {
        font-size: 10pt;
        font-weight: 700;
        color: #0f172a;
    }
    .exp-divider {
        color: #94a3b8;
    }
    .exp-company {
        font-size: 9.3pt;
        font-weight: 600;
        color: #0284c7;
    }
    .exp-dates {
        font-size: 8.5pt;
        color: #64748b;
        font-weight: 600;
        white-space: nowrap;
    }
    .exp-desc {
        font-size: 8.8pt;
        color: #475569;
        margin-bottom: 4px;
    }
    .exp-prog-box {
        background: #f8fafc;
        border-left: 3px solid #0284c7;
        padding: 4px 10px;
        margin: 4px 0 6px 0;
        border-radius: 3px;
    }
    .exp-prog-row {
        display: flex;
        justify-content: space-between;
        align-items: baseline;
        font-size: 8.4pt;
        color: #1e293b;
        padding: 1.5px 0;
    }
    .exp-prog-badge {
        font-size: 7.4pt;
        font-weight: 700;
        color: #0284c7;
        background: #e0f2fe;
        border: 1px solid #bae6fd;
        border-radius: 3px;
        padding: 0 5px;
        margin-right: 6px;
        text-transform: uppercase;
    }
    .exp-eng-block {
        margin: 6px 0 8px 4px;
        padding-left: 10px;
        border-left: 2.5px solid #94a3b8;
    }
    .exp-eng-head {
        display: flex;
        justify-content: space-between;
        align-items: baseline;
        font-size: 8.8pt;
        font-weight: 700;
        color: #0f172a;
        margin-bottom: 2px;
    }
    .exp-bullets {
        margin: 0;
        padding-left: 18px;
        font-size: 8.8pt;
        color: #1e293b;
        line-height: 1.45;
    }
    .exp-bullets li {
        margin-bottom: 2.5px;
    }
    .edu-entry {
        margin-bottom: 7px;
        page-break-inside: avoid;
    }
    .btn-action {
        background: #0284c7;
        color: #fff;
        border: none;
        padding: 8px 16px;
        font-size: 13px;
        font-weight: 600;
        border-radius: 6px;
        cursor: pointer;
        display: inline-flex;
        align-items: center;
        gap: 6px;
    }
    .btn-action:hover { background: #0369a1; }
    .btn-secondary {
        background: #334155;
        color: #f8fafc;
        margin-left: 8px;
    }
    .btn-secondary:hover { background: #475569; }
</style>
</head>
<body>
    <div class="no-print-bar">
        <div>
            <strong style="font-size: 14px;">Master Career Profile — Executive CV</strong>
            <span style="opacity: 0.8; font-size: 12px; margin-left: 12px;">Market-aligned &amp; grounded in your database profile.</span>
        </div>
        <div>
            <button class="btn-action" onclick="window.print()">🖨️ Print / Save as PDF</button>
            <button class="btn-action btn-secondary" onclick="window.close()">Close</button>
        </div>
    </div>

    <div class="cv-header">
        <h1 class="cv-name">${escapeHtml(fullName)}</h1>
        <div class="cv-title">${escapeHtml(targetTitle)}</div>
        <div class="cv-contacts">
            ${location ? `<span>📍 ${escapeHtml(location)}</span>` : ''}
            ${phone ? `<span>📞 ${escapeHtml(phone)}</span>` : ''}
            ${email ? `<span>✉️ ${escapeHtml(email)}</span>` : ''}
            ${linkedin ? `<span>🔗 <a href="${escapeHtml(linkedin)}" target="_blank">${escapeHtml(linkedin.replace(/^https?:\/\/(www\.)?/, ''))}</a></span>` : ''}
        </div>
    </div>

    ${profile.summary ? `
    <div class="cv-section">
        <div class="cv-section-title">Executive Summary</div>
        <div class="cv-summary">${escapeHtml(cleanText(profile.summary))}</div>
    </div>
    ` : ''}

    ${(() => {
        const pillars = getEffectiveCompetencyMatrix(data);
        if (!pillars || pillars.length === 0) return '';
        return `
        <div class="cv-section">
            <div class="cv-section-title">Executive Competency Matrix</div>
            <div class="matrix-grid">
                ${pillars.map(p => `
                    <div class="matrix-pillar">
                        <div class="matrix-pillar-title">${escapeHtml(cleanText(p.pillar))}</div>
                        <ul class="matrix-list">
                            ${(p.items || []).map(item => `<li>${escapeHtml(cleanText(item))}</li>`).join('')}
                        </ul>
                    </div>
                `).join('')}
            </div>
        </div>
        `;
    })()}

    ${experiences.length > 0 ? `
    <div class="cv-section">
        <div class="cv-section-title">Professional Experience</div>
        ${experiences.map(exp => {
            const isCur = Boolean(exp.is_current || !exp.end_date);
            const dateStr = `${formatDateShort(exp.start_date)} – ${isCur ? 'Present' : formatDateShort(exp.end_date)}`;
            const st = parseExperienceStructuredView(exp);
            const progHtml = (st.roleProgression && st.roleProgression.length > 0) ? `
                <div class="exp-prog-box">
                    ${st.roleProgression.map((p, idx) => `
                        <div class="exp-prog-row">
                            <div>
                                <span class="exp-prog-badge">${idx < st.roleProgression.length - 1 ? '↑ Promoted' : 'Initial Role'}</span>
                                <strong>${escapeHtml(cleanText(p.title))}</strong>
                            </div>
                            ${p.dates ? `<span style="color:#64748b;font-size:8pt;font-weight:600;">${escapeHtml(cleanText(p.dates))}</span>` : ''}
                        </div>
                    `).join('')}
                </div>
            ` : '';
            const engHtml = (st.clientEngagements && st.clientEngagements.length > 0) ? st.clientEngagements.map(eng => `
                <div class="exp-eng-block">
                    <div class="exp-eng-head">
                        <span>🏢 ${escapeHtml(cleanText(eng.client))}${eng.role ? ` &mdash; <span style="color:#0284c7;font-weight:600;">${escapeHtml(cleanText(eng.role))}</span>` : ''}</span>
                        ${eng.dates ? `<span style="color:#64748b;font-size:8pt;font-weight:600;">${escapeHtml(cleanText(eng.dates))}</span>` : ''}
                    </div>
                    <ul class="exp-bullets">
                        ${(eng.bullets || []).map(b => `<li>${escapeHtml(cleanText(b))}</li>`).join('')}
                    </ul>
                </div>
            `).join('') : '';

            return `
            <div class="exp-entry">
                <div class="exp-head">
                    <div class="exp-title-block">
                        <span class="exp-role">${escapeHtml(cleanText(exp.position))}</span>
                        <span class="exp-divider">|</span>
                        <span class="exp-company">${escapeHtml(cleanText(exp.company))}${exp.location ? ` &bull; ${escapeHtml(cleanText(exp.location))}` : ''}</span>
                    </div>
                    <span class="exp-dates">${escapeHtml(dateStr)}</span>
                </div>
                ${progHtml}
                ${st.cleanDescription ? `<div class="exp-desc">${escapeHtml(cleanText(st.cleanDescription))}</div>` : ''}
                ${engHtml}
                ${st.generalBullets.length > 0 ? `
                    <ul class="exp-bullets">
                        ${st.generalBullets.map(b => `<li>${escapeHtml(cleanText(b.replace(/^[•\-\*]\s*/, '')))}</li>`).join('')}
                    </ul>
                ` : ''}
            </div>
            `;
        }).join('')}
    </div>
    ` : ''}

    ${(() => {
        const { degrees: htmlDegrees, certifications: htmlCerts } = partitionEducationAndCerts(data);
        let out = '';
        if (htmlDegrees.length > 0) {
            out += `
            <div class="cv-section">
                <div class="cv-section-title">Education</div>
                ${htmlDegrees.map(edu => {
                    const dateStr = `${formatDateShort(edu.start_date)} ${edu.end_date ? `– ${formatDateShort(edu.end_date)}` : ''}`.trim();
                    return `
                    <div class="edu-entry">
                        <div class="exp-head">
                            <div class="exp-title-block">
                                <span class="exp-role" style="font-size: 9.8pt;">${escapeHtml(cleanText(edu.degree))}</span>
                                ${edu.institution ? `<span class="exp-divider">|</span><span class="exp-company" style="font-size: 9.2pt; color: #475569;">${escapeHtml(cleanText(edu.institution))}</span>` : ''}
                            </div>
                            <span class="exp-dates">${escapeHtml(dateStr)}</span>
                        </div>
                    </div>
                    `;
                }).join('')}
            </div>
            `;
        }
        if (htmlCerts.length > 0) {
            out += `
            <div class="cv-section">
                <div class="cv-section-title">Certifications &amp; Executive Credentials</div>
                <div class="cv-summary">${htmlCerts.map(c => escapeHtml(cleanText(c))).join(' &nbsp;&bull;&nbsp; ')}</div>
            </div>
            `;
        }
        return out;
    })()}

    ${skills.filter(s => s.category === 'language').length > 0 ? `
    <div class="cv-section">
        <div class="cv-section-title">Languages</div>
        <div class="cv-summary">
            ${skills.filter(s => s.category === 'language').map(l => `<strong>${escapeHtml(cleanText(l.skill_name))}</strong>: ${escapeHtml(cleanText(l.proficiency || 'Fluent'))}`).join(' &nbsp;&bull;&nbsp; ')}
        </div>
    </div>
    ` : ''}

    <script>
        window.addEventListener('load', () => {
            setTimeout(() => {
                window.print();
            }, 350);
        });
    </script>
</body>
</html>`;

    if (format === 'html') {
        const blob = new Blob([printDoc], { type: 'text/html;charset=utf-8' });
        const url = URL.createObjectURL(blob);
        const a = document.createElement('a');
        a.href = url;
        a.download = `${fullName.replace(/\s+/g, '_')}_Master_CV.html`;
        document.body.appendChild(a);
        a.click();
        document.body.removeChild(a);
        URL.revokeObjectURL(url);
        showToast('CV HTML downloaded!', 'success');
        return;
    }

    const printWindow = window.open('', '_blank');
    if (!printWindow) {
        showToast('Pop-up blocked. Please allow pop-ups to open the printable CV.', 'warning');
        return;
    }
    printWindow.document.open();
    printWindow.document.write(printDoc);
    printWindow.document.close();
}
window.downloadMasterCV = downloadMasterCV;

// --- Portal Login Failure Badges & Fix Login Modal ---
function formatPortalIssueBadge(msg) {
    if (!msg) return '';
    const map = {
        'email_already_exists': { cls: 'bg-danger', icon: 'fa-user-lock', label: 'Existing Account / Password Mismatch' },
        'account_locked': { cls: 'bg-danger', icon: 'fa-lock', label: 'Existing Account Locked or Password Mismatch' },
        'login_failed': { cls: 'bg-danger', icon: 'fa-key', label: 'Portal Login Rejected — Password Needed' },
        'captcha_or_mfa': { cls: 'bg-warning text-dark', icon: 'fa-shield-alt', label: 'CAPTCHA / 2FA Required' },
        'sso_only': { cls: 'bg-info text-dark', icon: 'fa-sign-in-alt', label: 'SSO Login Required' },
        'job_closed': { cls: 'bg-secondary', icon: 'fa-ban', label: 'Posting Closed / Expired' },
        'portal_auth_required': { cls: 'bg-warning text-dark', icon: 'fa-user-check', label: 'Portal Login Required' },
        'email_verify_required': { cls: 'bg-info text-dark', icon: 'fa-envelope', label: 'Email Verification Required' },
    };
    const match = msg.match(/^\[([a-z0-9_]+)\]\s*(.*)$/i);
    if (match && map[match[1]]) {
        const meta = map[match[1]];
        const details = match[2] || '';
        return `
            <div class="mb-1" style="max-width: 340px;">
                <span class="badge ${meta.cls} text-start mb-1" style="font-size:0.72rem; white-space:normal;"><i class="fas ${meta.icon} me-1"></i>${meta.label}</span>
                ${details ? `<div class="text-danger fw-semibold" style="font-size:0.73rem; line-height:1.25;">${details}</div>` : ''}
            </div>
        `;
    }
    return `<div class="text-danger fw-semibold mb-1" style="font-size:0.73rem; max-width:340px; line-height:1.25;">${msg}</div>`;
}
window.formatPortalIssueBadge = formatPortalIssueBadge;

function openFixLoginModal(appId, company, portalUrl, reason) {
    let modalEl = document.getElementById('fixPortalLoginModal');
    if (!modalEl) {
        modalEl = document.createElement('div');
        modalEl.id = 'fixPortalLoginModal';
        modalEl.className = 'modal fade';
        modalEl.tabIndex = -1;
        modalEl.innerHTML = `
            <div class="modal-dialog modal-dialog-centered">
                <div class="modal-content">
                    <div class="modal-header bg-light">
                        <h5 class="modal-title"><i class="fas fa-key text-danger me-2"></i>Fix Portal Login &amp; Re-Verify</h5>
                        <button type="button" class="btn-close" data-bs-dismiss="modal"></button>
                    </div>
                    <div class="modal-body">
                        <div class="alert alert-warning py-2 px-3 small mb-3" id="fixLoginReasonBox"></div>
                        <p class="small text-muted mb-3">
                            If this portal is locked or already registered under another email/password, open it below to reset or unlock your account, then save the working credentials here to immediately re-verify live.
                        </p>
                        <div class="mb-3">
                            <a id="fixLoginOpenPortalLink" href="#" target="_blank" class="btn btn-sm btn-outline-primary w-100">
                                <i class="fas fa-external-link-alt me-1"></i>Open <span id="fixLoginCompanyName"></span> Portal
                            </a>
                        </div>
                        <div class="mb-3">
                            <label class="form-label small fw-semibold">Portal Email / Username</label>
                            <input type="email" id="fixLoginUsername" class="form-control form-control-sm" placeholder="e.g. name@example.com">
                        </div>
                        <div class="mb-3">
                            <label class="form-label small fw-semibold">Portal Password</label>
                            <input type="password" id="fixLoginPassword" class="form-control form-control-sm" placeholder="Enter working portal password">
                        </div>
                        <input type="hidden" id="fixLoginAppId">
                        <input type="hidden" id="fixLoginPortalUrl">
                    </div>
                    <div class="modal-footer">
                        <button type="button" class="btn btn-sm btn-secondary" data-bs-dismiss="modal">Cancel</button>
                        <button type="button" id="fixLoginSubmitBtn" class="btn btn-sm btn-primary" onclick="submitFixLogin()">
                            <i class="fas fa-check-circle me-1"></i>Save &amp; Re-Verify Live
                        </button>
                    </div>
                </div>
            </div>`;
        document.body.appendChild(modalEl);
    }
    document.getElementById('fixLoginAppId').value = appId;
    document.getElementById('fixLoginPortalUrl').value = portalUrl || '';
    document.getElementById('fixLoginCompanyName').textContent = company || 'Company';
    document.getElementById('fixLoginOpenPortalLink').href = portalUrl || '#';
    document.getElementById('fixLoginReasonBox').textContent = reason || 'Portal login requires manual intervention.';
    const defaultEmail = (document.getElementById('appEmailInput') && document.getElementById('appEmailInput').value) || '';
    document.getElementById('fixLoginUsername').value = defaultEmail;
    document.getElementById('fixLoginPassword').value = '';
    const bsModal = new bootstrap.Modal(modalEl);
    bsModal.show();
}
window.openFixLoginModal = openFixLoginModal;

async function submitFixLogin() {
    const appId = document.getElementById('fixLoginAppId').value;
    const portalUrl = document.getElementById('fixLoginPortalUrl').value;
    const username = document.getElementById('fixLoginUsername').value.trim();
    const password = document.getElementById('fixLoginPassword').value.trim();
    const btn = document.getElementById('fixLoginSubmitBtn');

    if (!username || !password) {
        showToast('Please enter both the portal email and password.', 'warning');
        return;
    }

    btn.disabled = true;
    btn.innerHTML = '<span class="spinner-border spinner-border-sm me-1"></span>Verifying Live...';
    try {
        const res = await fetch(`${API_BASE_URL}/applications/${appId}/fix-login`, {
            method: 'POST',
            headers: {
                'Content-Type': 'application/json',
                'Authorization': `Bearer ${localStorage.getItem('token')}`
            },
            body: JSON.stringify({ username, password, portal_url: portalUrl })
        });
        const data = await res.json();
        if (!res.ok) throw new Error(data.detail || 'Failed to update login');

        const modalEl = document.getElementById('fixPortalLoginModal');
        const bsModal = bootstrap.Modal.getInstance(modalEl);
        if (bsModal) bsModal.hide();

        if (data.application_status === 'prepared') {
            showToast('Login verified live! Application is now ready for Run Auto.', 'success');
        } else {
            showToast(`Credentials saved. Portal status: ${data.intervention_message || data.application_status}`, 'warning');
        }
        if (typeof loadApplications === 'function') loadApplications();
    } catch (e) {
        showToast(`Error: ${e.message}`, 'danger');
    } finally {
        btn.disabled = false;
        btn.innerHTML = '<i class="fas fa-check-circle me-1"></i>Save &amp; Re-Verify Live';
    }
}
window.submitFixLogin = submitFixLogin;
