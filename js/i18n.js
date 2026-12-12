(function () {
    'use strict';

    const STORAGE_KEY = 'pla_lang';

    // Bidirectional [zh-TW, en] dictionary for shared navigation, headings, labels & tables
    const PAIRS = [
        // Navbar
        ['首頁', 'Home'],
        ['機器學習預測', 'ML Prediction'],
        ['機場天氣', 'Airport Weather'],
        ['日本防衛省', 'Japan MOD'],
        ['台海通過', 'Strait Transits'],
        ['2026 事件軸', '2026 Timeline'],
        ['軍事新聞', 'News'],
        ['研究文章', 'Articles'],
        ['資料下載', 'Download'],

        // index.html
        ['共機擾台數據儀表板', 'PLA Aircraft Sorties Data Dashboard'],
        ['多代理系統驅動的台海軍事動態互動分析', 'Interactive Military Activities Analysis powered by Multi-Agent System'],
        ['研究總覽', 'Research Overview'],
        ['多來源爬蟲代理', 'Multi-Source Scraper Agents'],
        ['機器學習預測模組', 'ML Prediction Module'],
        ['預期成果', 'Expected Outcomes'],
        ['資料蒐集代理', 'Data Collection Agents'],
        ['新聞分類器', 'News Classifier'],
        ['未來 7 日共機架次預測', '7-Day Sortie Forecast'],
        ['預測趨勢（近 21 日實際 + 未來 7 日預測）', 'Forecast Trend (21-Day History + 7-Day Prediction)'],
        ['風險等級分布', 'Risk Distribution'],
        ['海峽位置與穿越事件', 'Strait Locations & Transit Events'],
        ['總筆數', 'Total Records'],
        ['日均架次', 'Avg Daily Sorties'],
        ['單日最高架次', 'Max Sorties'],
        ['資料區間', 'Date Range'],
        ['近 6 個月共機擾台架次', 'PLA Aircraft Sorties - Last 6 Months'],
        ['星期活動分布', 'Weekday Activity Pattern'],

        // prediction.html
        ['機器學習預測代理', 'ML Prediction Agent'],
        ['共機擾台架次機器學習預測（未來 7 日）', 'Machine Learning predictions for PLA aircraft sorties (7-day forecast)'],
        ['模型準確度統計', 'Model Accuracy Statistics (預測準確度統計)'],
        ['7 日預測', '7-Day Forecast'],
        ['預測 vs 實際', 'Predicted vs Actual'],
        ['預測誤差', 'Prediction Error'],
        ['近 60 天實際值 + 未來 7 天預測', 'Historical Sorties (60 Days) + 7-Day Forecast (近60天實際值 + 7天預測)'],
        ['歷史預測 vs 實際值', 'Predicted vs Actual Values (歷史預測 vs 實際值)'],
        ['預測誤差趨勢', 'Prediction Error Over Time (預測誤差趨勢)'],
        ['預測歷史記錄', 'Prediction History (預測歷史記錄)'],
        ['日期', 'Date'],
        ['星期', 'Day'],
        ['預測值', 'Predicted'],
        ['實際值', 'Actual'],
        ['誤差', 'Error'],
        ['95% 區間', '95% CI'],
        ['爆量機率', 'High Prob.'],
        ['風險', 'Risk'],
        ['關於預測模型', 'About the Prediction Model'],
        ['風險等級定義', 'Risk Level Definitions'],

        // weather.html
        ['機場天氣代理', 'Airport Weather Agent'],
        ['共軍關鍵機場天氣預報監測（未來 7 日）', 'Weather forecast monitoring for key PLA airfields (7-day forecast)'],
        ['機場位置與即時天氣', 'Airport Locations & Current Conditions'],
        ['機場天氣摘要', 'Airport Weather Summary'],
        ['詳細天氣資料', 'Detailed Weather Data'],
        ['機場', 'Airport'],
        ['城市', 'City'],
        ['氣溫 (最低/最高)', 'Temp (Min/Max)'],
        ['風速 (平均/最大)', 'Wind (Avg/Max)'],
        ['陣風', 'Gust'],
        ['降雨', 'Precip'],
        ['雲量 %', 'Cloud %'],
        ['適航', 'Flight OK'],
        ['適航條件', 'Flight Conditions'],
        ['風險評估', 'Risk Assessment'],

        // japan.html
        ['日本防衛省動態代理', 'Japan MOD Agent'],
        ['日本防衛省統合幕僚監部艦機通報監測', 'Naval transit monitoring from Japan Joint Staff Office (統合幕僚監部)'],
        ['累計穿越事件', 'Total Transit Events'],
        ['與那國', 'Yonaguni (與那國)'],
        ['宮古', 'Miyako (宮古)'],
        ['聯合演訓', 'Joint Exercises'],
        ['最新艦艇動向', 'Latest Naval Transit Reports (最新艦艇動向)'],
        ['各海峽穿越次數', 'Transit Events by Strait'],
        ['每月穿越趨勢', 'Monthly Transit Trend'],
        ['近期穿越事件（最新 100 筆）', 'Recent Transit Events (Latest 100)'],
        ['共機架次', 'PLA Sorties'],
        ['方向', 'Direction'],
        ['艦型', 'Vessel Type'],
        ['備註', 'Remarks'],

        // transits.html
        ['外國軍艦通過台灣海峽', 'Foreign Warship Taiwan Strait Transits'],
        ['總紀錄數', 'Total Transits'],
        ['今年通過次數', 'This Year'],
        ['涉及國家數', 'Countries'],
        ['最近一次', 'Latest Transit'],
        ['歷年通過次數', 'Annual Transits'],
        ['國家分布', 'By Country'],
        ['通過紀錄', 'Transit Records'],

        // news.html
        ['新聞分類代理', 'News Classifier Agent'],
        ['AI 分類台海軍事動態相關新聞', 'AI-classified news articles related to Taiwan Strait military activities'],
        ['台灣聲明', 'TW Statement'],
        ['中國聲明', 'CN Statement'],
        ['美國聲明', 'US Statement'],
        ['美台互動', 'US-TW Interaction'],
        ['軍事演習', 'Military Exercise'],
        ['外艦動態', 'Foreign Ship'],
        ['官媒與評論', 'CCP News/Blog'],
        ['依類別統計', 'Articles by Category'],
        ['情緒分布', 'Sentiment Distribution'],
        ['情緒時間趨勢', 'Sentiment Trend Over Time'],
        ['依類別篩選', 'Filter by Category'],
        ['全部', 'All'],
        ['區域安全', 'Regional Security'],
        ['載入更多', '載入更多 (Load more)'],

        // articles.html & download.html
        ['研究文章', 'Research Articles'],
        ['台海軍事動態深度分析與研究', 'In-depth analysis and research on PLA military activities'],
        ['資料下載中心', 'Data Download Center'],
        ['瀏覽並下載所有共軍軍事動態資料集', 'Access and download all PLA military activity datasets'],
        ['資料探索器', 'Data Explorer'],
        ['套用篩選', 'Apply Filter'],
        ['共機架次', 'PLA Aircraft Sorties'],
        ['共艦艘次', 'PLA Vessel Sorties'],
        ['主要欄位：', 'Key Fields:'],
        ['下載 CSV', 'Download CSV'],
        ['在 GitHub 檢視', 'View on GitHub'],
        ['程式化存取', 'Programmatic Access']
    ];

    const zhToEn = new Map();
    const enToZh = new Map();
    PAIRS.forEach(([zh, en]) => {
        if (!zhToEn.has(zh)) zhToEn.set(zh, en);
        if (!enToZh.has(en)) enToZh.set(en, zh);
    });

    const nodeOriginal = new WeakMap();

    function resolveInitialLang() {
        try {
            const q = new URLSearchParams(window.location.search).get('lang');
            if (q === 'en' || q === 'zh') {
                localStorage.setItem(STORAGE_KEY, q);
                return q;
            }
            const saved = localStorage.getItem(STORAGE_KEY);
            if (saved === 'en' || saved === 'zh') return saved;
        } catch (e) {}
        return 'zh';
    }

    let currentLang = resolveInitialLang();

    function translateTextNodes(root, lang) {
        const walker = document.createTreeWalker(root, NodeFilter.SHOW_TEXT, null);
        let node;
        while ((node = walker.nextNode())) {
            const pTag = node.parentElement && node.parentElement.tagName;
            if (!pTag || pTag === 'SCRIPT' || pTag === 'STYLE' || pTag === 'NOSCRIPT') continue;
            if (node.parentElement.closest && node.parentElement.closest('.pla-lang-switch')) continue;

            if (!nodeOriginal.has(node)) {
                nodeOriginal.set(node, node.nodeValue);
            }
            const raw = node.nodeValue;
            const trimmed = raw.replace(/\s+/g, ' ').trim();
            if (!trimmed) continue;

            const dict = lang === 'en' ? zhToEn : enToZh;
            const mapped = dict.get(trimmed);
            if (mapped) {
                const lead = raw.match(/^\s*/)[0];
                const trail = raw.match(/\s*$/)[0];
                node.nodeValue = lead + mapped + trail;
            }
        }
    }

    function applyExplicitAttrs(root, lang) {
        root.querySelectorAll('[data-i18n-zh][data-i18n-en]').forEach(el => {
            el.textContent = lang === 'en' ? el.getAttribute('data-i18n-en') : el.getAttribute('data-i18n-zh');
        });
    }

    function updateToggleUI() {
        document.querySelectorAll('.pla-lang-switch button').forEach(btn => {
            btn.classList.toggle('is-active', btn.dataset.lang === currentLang);
        });
    }

    function apply(root) {
        const target = root || document.body;
        if (!target) return;
        document.documentElement.lang = currentLang === 'en' ? 'en' : 'zh-TW';
        applyExplicitAttrs(target, currentLang);
        translateTextNodes(target, currentLang);
        updateToggleUI();
    }

    function setLang(lang) {
        if (lang !== 'en' && lang !== 'zh') return;
        currentLang = lang;
        try {
            localStorage.setItem(STORAGE_KEY, lang);
        } catch (e) {}
        apply(document.body);
        window.dispatchEvent(new CustomEvent('pla-lang-change', { detail: { lang } }));
    }

    function injectStyles() {
        if (document.getElementById('pla-i18n-style')) return;
        const style = document.createElement('style');
        style.id = 'pla-i18n-style';
        style.textContent = `
            .pla-lang-switch {
                display: inline-flex;
                align-items: center;
                background: rgba(255, 255, 255, 0.14);
                border: 1px solid rgba(255, 255, 255, 0.28);
                border-radius: 999px;
                padding: 2px;
                margin-left: 0.6rem;
                vertical-align: middle;
            }
            .pla-lang-switch button {
                border: none;
                background: transparent;
                color: rgba(255, 255, 255, 0.82);
                font-size: 0.78rem;
                font-weight: 700;
                padding: 0.2rem 0.58rem;
                border-radius: 999px;
                cursor: pointer;
                line-height: 1.3;
                transition: background 0.15s, color 0.15s;
            }
            .pla-lang-switch button.is-active {
                background: #fff;
                color: #112236;
            }
        `;
        document.head.appendChild(style);
    }

    function mountSwitcher() {
        if (document.querySelector('.pla-lang-switch')) return;
        const container = document.querySelector('.navbar-nav') || document.querySelector('.nav-links');
        if (!container) return;

        const wrap = document.createElement('div');
        wrap.className = 'pla-lang-switch';
        wrap.setAttribute('role', 'group');
        wrap.setAttribute('aria-label', 'Language switcher');
        wrap.innerHTML = '<button type="button" data-lang="zh">繁中</button><button type="button" data-lang="en">EN</button>';
        wrap.querySelectorAll('button').forEach(btn => {
            btn.addEventListener('click', () => setLang(btn.dataset.lang));
        });

        if (container.tagName === 'UL') {
            const li = document.createElement('li');
            li.className = 'nav-item d-flex align-items-center';
            li.appendChild(wrap);
            container.appendChild(li);
        } else {
            container.appendChild(wrap);
        }
        updateToggleUI();
    }

    window.PlaI18n = {
        getLang: () => currentLang,
        setLang,
        toggleLang: () => setLang(currentLang === 'en' ? 'zh' : 'en'),
        t: (zh, en) => (currentLang === 'en' ? en : zh),
        apply
    };

    function boot() {
        injectStyles();
        mountSwitcher();
        apply(document.body);
    }

    if (document.readyState === 'loading') {
        document.addEventListener('DOMContentLoaded', boot);
    } else {
        boot();
    }
    window.addEventListener('load', () => apply(document.body));
})();
