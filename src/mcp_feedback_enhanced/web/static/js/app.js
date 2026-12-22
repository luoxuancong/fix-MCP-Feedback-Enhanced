/**
 * MCP Feedback Enhanced - 主應用程式
 * =================================
 *
 * 模組化重構版本，整合所有功能模組
 * 依賴模組載入順序：utils -> websocket-manager -> connection-monitor ->
 *                  session-manager -> image-handler -> settings-manager -> ui-manager -> app
 */

(function() {
    'use strict';

    // 確保命名空間存在
    window.MCPFeedback = window.MCPFeedback || {};
    const Utils = window.MCPFeedback.Utils;

    /**
     * 主應用程式建構函數
     */
    function FeedbackApp(sessionId, projectDirectory) {
        // 會話信息
        this.sessionId = sessionId;
        this.currentSessionId = sessionId;
        this.currentProject = projectDirectory;
        this.awaitingStatus = true;
        this.inFlight = null;
        this.draftNeedsReview = false;

        // 模組管理器
        this.webSocketManager = null;
        this.connectionMonitor = null;
        this.sessionManager = null;
        this.imageHandler = null;
        this.settingsManager = null;
        this.uiManager = null;

        // 提示詞管理器
        this.promptManager = null;
        this.promptModal = null;
        this.promptSettingsUI = null;
        this.promptInputButtons = null;

        // 音效管理器
        this.audioManager = null;
        this.audioSettingsUI = null;

        // 通知管理器
        this.notificationManager = null;
        this.notificationSettings = null;

        // 自動提交管理器
        this.autoSubmitManager = null;

        // 撤回窗口（提交後短暫扣留）與 AI 工作期間的糾正，頁面缺少對應元素時為 null
        this.pendingSendManager = null;
        this.interruptManager = null;
        // 伺服器在 status_update 裡告知它支援哪些功能；舊版伺服器沒有，視為都不支援
        this.serverCapabilities = {};

        // 應用程式狀態
        this.isInitialized = false;
        this.pendingSubmission = null;

        // AI 端的 interactive_feedback 調用是否已被 Cursor 取消（由伺服器的 status_update 帶來）
        this.callInterrupted = false;
        // 軟超時返回後 AI 是否一直沒有重新呼叫本工具（同樣由 status_update 帶來）
        this.resumeOverdue = false;

        // 初始化防抖函數
        this.initDebounceHandlers();

        console.log('🚀 FeedbackApp 建構函數初始化完成');
    }

    /**
     * 初始化防抖處理器
     */
    FeedbackApp.prototype.initDebounceHandlers = function() {
        // 為自動提交檢查添加防抖
        this._debouncedCheckAndStartAutoSubmit = window.MCPFeedback.Utils.DOM.debounce(
            this._originalCheckAndStartAutoSubmit.bind(this),
            200,
            false
        );

    };

    /**
     * 初始化應用程式
     */
    FeedbackApp.prototype.init = function() {
        const self = this;

        console.log('🚀 初始化 MCP Feedback Enhanced 應用程式');

        return new Promise(function(resolve, reject) {
            try {
                // 等待國際化系統
                self.waitForI18n()
                    .then(function() {
                        return self.initializeManagers();
                    })
                    .then(function() {
                        return self.setupEventListeners();
                    })
                    .then(function() {
                        return self.setupCleanupHandlers();
                    })
                    .then(function() {
                        self.isInitialized = true;
                        console.log('✅ MCP Feedback Enhanced 應用程式初始化完成');
                        resolve();
                    })
                    .catch(function(error) {
                        console.error('❌ 應用程式初始化失敗:', error);
                        reject(error);
                    });
            } catch (error) {
                console.error('❌ 應用程式初始化異常:', error);
                reject(error);
            }
        });
    };

    /**
     * 等待國際化系統載入
     */
    FeedbackApp.prototype.waitForI18n = function() {
        return new Promise(function(resolve) {
            if (window.i18nManager) {
                window.i18nManager.init().then(resolve).catch(resolve);
            } else {
                resolve();
            }
        });
    };

    /**
     * 初始化所有管理器
     */
    FeedbackApp.prototype.initializeManagers = function() {
        const self = this;

        return new Promise(function(resolve, reject) {
            try {
                console.log('🔧 初始化管理器...');

                // 1. 初始化設定管理器
                self.settingsManager = new window.MCPFeedback.SettingsManager({
                    onSettingsChange: function(settings) {
                        self.handleSettingsChange(settings);
                    },
                    onLanguageChange: function(language) {
                        self.handleLanguageChange(language);
                    },
                    onAutoSubmitStateChange: function(enabled, settings) {
                        self.handleAutoSubmitStateChange(enabled, settings);
                    }
                });

                // 2. 載入設定
                self.settingsManager.loadSettings()
                    .then(function(settings) {
                        console.log('📋 設定載入完成:', settings);

                        // 3. 初始化 UI 管理器
                        self.uiManager = new window.MCPFeedback.UIManager({
                            // 移除 activeTab - 頁籤切換無需持久化
                            layoutMode: settings.layoutMode,
                            onTabChange: function(tabName) {
                                self.handleTabChange(tabName);
                            },
                            onLayoutModeChange: function(layoutMode) {
                                self.handleLayoutModeChange(layoutMode);
                            }
                        });



                        // 5. 初始化連線監控器
                        self.connectionMonitor = new window.MCPFeedback.ConnectionMonitor({
                            onStatusChange: function(status, message) {
                                console.log('🔍 連線狀態變更:', status, message);
                            },
                            onQualityChange: function(quality, latency) {
                                console.log('🔍 連線品質變更:', quality, latency + 'ms');
                            }
                        });

                        // 6. 初始化會話管理器
                        self.sessionManager = new window.MCPFeedback.SessionManager({
                            settingsManager: self.settingsManager,
                            onSessionChange: function(sessionData) {
                                console.log('📋 會話變更:', sessionData);
                            },
                            onSessionSelect: function(sessionId) {
                                console.log('📋 會話選擇:', sessionId);
                            }
                        });

                        // 7. 初始化 WebSocket 管理器
                        self.webSocketManager = new window.MCPFeedback.WebSocketManager({
                            connectionMonitor: self.connectionMonitor,
                            getSessionId: function() { return self.currentSessionId; },
                            onOpen: function() {
                                self.handleWebSocketOpen();
                            },
                            onMessage: function(data) {
                                self.handleWebSocketMessage(data);
                            },
                            onClose: function(event) {
                                self.handleWebSocketClose(event);
                            },
                            onConnectionStatusChange: function(status, text) {
                                self.uiManager.updateConnectionStatus(status, text);
                                // 同時更新連線監控器
                                if (self.connectionMonitor) {
                                    self.connectionMonitor.updateConnectionStatus(status, text);
                                }
                            }
                        });

                        // 8. 初始化圖片處理器
                        self.imageHandler = new window.MCPFeedback.ImageHandler({
                            imageSizeLimit: settings.imageSizeLimit,
                            onImagesChanged: function() { self.onDraftInput(); },
                            enableBase64Detail: settings.enableBase64Detail,
                            layoutMode: settings.layoutMode,
                            onSettingsChange: function() {
                                self.saveImageSettings();
                            }
                        });

                        // 9. 初始化提示詞管理器
                        self.initializePromptManagers();

                        // 10. 初始化音效管理器
                        self.initializeAudioManagers();

                        // 11. 初始化通知管理器
                        self.initializeNotificationManager();

                        // 12. 初始化自動提交管理器
                        self.initializeAutoSubmitManager();

                        // 13. 初始化 Textarea 高度管理器
                        self.initializeTextareaHeightManager();

                        // 13.1 初始化撤回窗口與 AI 工作期間的糾正
                        self.initializePendingSendManager();
                        self.initializeInterruptManager();

                        // 14. 應用設定到 UI
                        self.settingsManager.applyToUI();

                        // 15. 初始化各個管理器
                        self.uiManager.initTabs();
                        self.imageHandler.init();

                        // 16. 檢查並啟動自動提交（如果條件滿足）
                        setTimeout(function() {
                            self.checkAndStartAutoSubmit();
                        }, 500); // 延遲 500ms 確保所有初始化完成

                        // 17. 播放啟動音效（如果音效已啟用）
                        setTimeout(function() {
                            if (self.audioManager) {
                                self.audioManager.playStartupNotification();
                            }
                        }, 800); // 延遲 800ms 確保所有初始化完成且避免與其他音效衝突

                        // 17. 初始化會話超時設定
                        if (self.settingsManager.get('sessionTimeoutEnabled')) {
                            const timeoutSettings = {
                                enabled: self.settingsManager.get('sessionTimeoutEnabled'),
                                seconds: self.settingsManager.get('sessionTimeoutSeconds')
                            };
                            self.webSocketManager.updateSessionTimeoutSettings(timeoutSettings);
                        }

                        // 18. 建立 WebSocket 連接
                        self.webSocketManager.connect();

                        resolve();
                    })
                    .catch(reject);
            } catch (error) {
                reject(error);
            }
        });
    };

    /**
     * 設置事件監聽器
     */
    FeedbackApp.prototype.setupEventListeners = function() {
        const self = this;

        return new Promise(function(resolve) {
            // 提交按鈕事件
            const submitButtons = [
                window.MCPFeedback.Utils.safeQuerySelector('#submitBtn')
            ].filter(function(btn) { return btn !== null; });

            submitButtons.forEach(function(button) {
                button.addEventListener('click', function() {
                    self.submitFeedback();
                });
            });

            // 取消按鈕事件 - 已移除取消按鈕，保留 ESC 快捷鍵功能

            // 複製用戶內容按鈕
            const input = window.MCPFeedback.Utils.safeQuerySelector('#combinedFeedbackText');
            if (input) {
                input.addEventListener('input', function() { self.onDraftInput(); });
            }

            const copyUserFeedback = window.MCPFeedback.Utils.safeQuerySelector('#copyUserFeedback');
            if (copyUserFeedback) {
                copyUserFeedback.addEventListener('click', function(e) {
                    e.preventDefault();
                    self.copyUserFeedback();
                });
            }

            // 快捷鍵
            document.addEventListener('keydown', function(e) {
                // Ctrl+Enter 提交回饋
                if ((e.ctrlKey || e.metaKey) && e.key === 'Enter') {
                    e.preventDefault();
                    self.submitFeedback();
                }

                // Ctrl+I 聚焦輸入框
                if ((e.ctrlKey || e.metaKey) && e.key === 'i') {
                    e.preventDefault();
                    self.focusInput();
                }

                // ESC 鍵功能已移除 - 避免意外清空用戶輸入的文字
            });

            // 倒數計時器暫停/恢復按鈕
            const countdownPauseBtn = window.MCPFeedback.Utils.safeQuerySelector('#countdownPauseBtn');
            if (countdownPauseBtn) {
                countdownPauseBtn.addEventListener('click', function(e) {
                    e.preventDefault();
                    if (self.autoSubmitManager) {
                        self.autoSubmitManager.togglePause();
                    }
                });
            }

            // 設置設定管理器的事件監聽器
            self.settingsManager.setupEventListeners();

            // 設置用戶活動監聽（用於重置會話超時）
            self.setupUserActivityListeners();

            console.log('✅ 事件監聽器設置完成');
            resolve();
        });
    };

    /**
     * 設置清理處理器
     */
    FeedbackApp.prototype.setupCleanupHandlers = function() {
        const self = this;

        return new Promise(function(resolve) {
            window.addEventListener('beforeunload', function() {
                self.saveDraft();
                self.cleanup();
            });

            console.log('✅ 清理處理器設置完成');
            resolve();
        });
    };

    /**
     * 處理設定變更
     */
    FeedbackApp.prototype.handleSettingsChange = function(settings) {
        console.log('🔧 處理設定變更:', settings);

        // 更新圖片處理器設定
        if (this.imageHandler) {
            this.imageHandler.updateSettings(settings);
        }



        // 更新 UI 管理器佈局模式
        if (this.uiManager && settings.layoutMode) {
            this.uiManager.applyLayoutMode(settings.layoutMode);
        }
    };

    /**
     * 處理語言變更
     */
    FeedbackApp.prototype.handleLanguageChange = function(language) {
        console.log('🌐 處理語言變更:', language);

        // 更新 UI 顯示
        if (this.uiManager) {
            this.uiManager.updateStatusIndicator();
        }


    };

    /**
     * 處理頁籤變更
     */
    FeedbackApp.prototype.handleTabChange = function(tabName) {
        console.log('📋 處理頁籤變更:', tabName);

        // 重新初始化圖片處理器（確保使用正確的佈局模式元素）
        if (this.imageHandler) {
            const layoutMode = this.settingsManager.get('layoutMode');
            this.imageHandler.reinitialize(layoutMode);
        }

        // 移除頁籤狀態保存 - 頁籤切換無需持久化
        // this.settingsManager.set('activeTab', tabName);
    };

    /**
     * 處理佈局模式變更
     */
    FeedbackApp.prototype.handleLayoutModeChange = function(layoutMode) {
        console.log('🎨 處理佈局模式變更:', layoutMode);

        // 重新初始化圖片處理器
        if (this.imageHandler) {
            this.imageHandler.reinitialize(layoutMode);
        }
    };

    /**
     * 保存圖片設定
     */
    FeedbackApp.prototype.saveImageSettings = function() {
        if (this.imageHandler && this.settingsManager) {
            this.settingsManager.setMultiple({
                imageSizeLimit: this.imageHandler.imageSizeLimit,
                enableBase64Detail: this.imageHandler.enableBase64Detail
            });
        }
    };

    /**
     * 初始化提示詞管理器
     */
    FeedbackApp.prototype.initializePromptManagers = function() {
        console.log('📝 初始化提示詞管理器...');

        try {
            // 檢查提示詞模組是否已載入
            if (!window.MCPFeedback.Prompt) {
                console.warn('⚠️ 提示詞模組未載入，跳過初始化');
                return;
            }

            // 1. 初始化提示詞管理器
            this.promptManager = new window.MCPFeedback.Prompt.PromptManager({
                settingsManager: this.settingsManager
            });
            this.promptManager.init();

            // 2. 初始化提示詞彈窗
            this.promptModal = new window.MCPFeedback.Prompt.PromptModal();

            // 3. 初始化設定頁籤 UI
            this.promptSettingsUI = new window.MCPFeedback.Prompt.PromptSettingsUI({
                promptManager: this.promptManager,
                promptModal: this.promptModal,
                settingsManager: this.settingsManager
            });
            this.promptSettingsUI.init('#promptManagementContainer');

            // 4. 初始化輸入按鈕
            this.promptInputButtons = new window.MCPFeedback.Prompt.PromptInputButtons({
                promptManager: this.promptManager,
                promptModal: this.promptModal
            });

            // 初始化輸入按鈕到回饋輸入區域
            const inputContainers = [
                '#combinedFeedbackText'    // 工作區分頁的 textarea
            ];
            this.promptInputButtons.init(inputContainers);

            console.log('✅ 提示詞管理器初始化完成');

        } catch (error) {
            console.error('❌ 提示詞管理器初始化失敗:', error);
        }
    };

    /**
     * 初始化音效管理器
     */
    FeedbackApp.prototype.initializeAudioManagers = function() {
        console.log('🔊 初始化音效管理器...');

        try {
            // 檢查音效模組是否已載入
            if (!window.MCPFeedback.AudioManager) {
                console.warn('⚠️ 音效模組未載入，跳過初始化');
                return;
            }

            // 1. 初始化音效管理器
            this.audioManager = new window.MCPFeedback.AudioManager({
                settingsManager: this.settingsManager,
                onSettingsChange: function(settings) {
                    console.log('🔊 音效設定已變更:', settings);
                }
            });
            this.audioManager.initialize();

            // 2. 初始化音效設定 UI
            this.audioSettingsUI = new window.MCPFeedback.AudioSettingsUI({
                container: document.querySelector('#audioManagementContainer'),
                audioManager: this.audioManager,
                t: window.i18nManager ? window.i18nManager.t.bind(window.i18nManager) : function(key, defaultValue) { return defaultValue || key; }
            });
            this.audioSettingsUI.initialize();

            console.log('✅ 音效管理器初始化完成');

        } catch (error) {
            console.error('❌ 音效管理器初始化失敗:', error);
        }
    };

    /**
     * 初始化通知管理器
     */
    FeedbackApp.prototype.initializeNotificationManager = function() {
        console.log('🔔 初始化通知管理器...');

        try {
            // 檢查通知模組是否已載入
            if (!window.MCPFeedback.NotificationManager) {
                console.warn('⚠️ 通知模組未載入，跳過初始化');
                return;
            }

            // 1. 初始化通知管理器
            this.notificationManager = new window.MCPFeedback.NotificationManager({
                t: window.i18nManager ? window.i18nManager.t.bind(window.i18nManager) : function(key, defaultValue) { return defaultValue || key; }
            });
            this.notificationManager.initialize();

            // 2. 初始化通知設定 UI
            if (window.MCPFeedback.NotificationSettings) {
                const notificationContainer = document.querySelector('#notificationSettingsContainer');
                console.log('🔍 通知設定容器:', notificationContainer);
                
                if (notificationContainer) {
                    this.notificationSettings = new window.MCPFeedback.NotificationSettings({
                        container: notificationContainer,
                        notificationManager: this.notificationManager,
                        t: window.i18nManager ? window.i18nManager.t.bind(window.i18nManager) : function(key, defaultValue) { return defaultValue || key; }
                    });
                    this.notificationSettings.initialize();
                    console.log('✅ 通知設定 UI 初始化完成');
                } else {
                    console.error('❌ 找不到通知設定容器元素 notificationSettingsContainer');
                }
            } else {
                console.warn('⚠️ NotificationSettings 模組未載入');
            }

            console.log('✅ 通知管理器初始化完成');

        } catch (error) {
            console.error('❌ 通知管理器初始化失敗:', error);
        }
    };

    /**
     * 初始化 Textarea 高度管理器
     */
    FeedbackApp.prototype.initializeTextareaHeightManager = function() {
        console.log('📏 初始化 Textarea 高度管理器...');

        try {
            // 檢查 TextareaHeightManager 模組是否已載入
            if (!window.MCPFeedback.TextareaHeightManager) {
                console.warn('⚠️ TextareaHeightManager 模組未載入，跳過初始化');
                return;
            }

            // 建立 TextareaHeightManager 實例
            this.textareaHeightManager = new window.MCPFeedback.TextareaHeightManager({
                settingsManager: this.settingsManager,
                debounceDelay: 500 // 500ms 防抖延遲
            });

            // 初始化管理器
            this.textareaHeightManager.initialize();

            // 註冊 combinedFeedbackText textarea
            const success = this.textareaHeightManager.registerTextarea(
                'combinedFeedbackText',
                'combinedFeedbackTextHeight'
            );

            if (success) {
                console.log('✅ combinedFeedbackText 高度管理已啟用');
            } else {
                console.warn('⚠️ combinedFeedbackText 註冊失敗');
            }

            console.log('✅ Textarea 高度管理器初始化完成');

        } catch (error) {
            console.error('❌ Textarea 高度管理器初始化失敗:', error);
        }
    };

    /**
     * 初始化撤回窗口：提交後先扣留幾秒才真正送給 AI，期間可撤回修改
     *
     * 頁面沒有倒數條元素（舊模板）時不啟用，行為與以往完全一致。
     */
    FeedbackApp.prototype.initializePendingSendManager = function() {
        const feedbackModules = window.MCPFeedback;
        if (!feedbackModules.PendingSendManager || !feedbackModules.createPendingSendView) {
            console.warn('⚠️ PendingSendManager 模組未載入，跳過撤回窗口');
            return;
        }
        const view = feedbackModules.createPendingSendView();
        if (!view) {
            console.warn('⚠️ 頁面沒有撤回窗口的元素，跳過');
            return;
        }

        const self = this;
        this.pendingSendManager = new feedbackModules.PendingSendManager({
            send: function(message) {
                return self.webSocketManager.send({ ...message, session_id: self.currentSessionId });
            },
            view: view,
            ui: this.uiManager,
            constants: feedbackModules.Utils.CONSTANTS,
            restoreDraft: function(draft) {
                self.restoreFeedbackDraft(draft);
            },
            recordMessage: function() {
                self.confirmSubmission();
            },
            notify: function(text, type) {
                feedbackModules.Utils.showMessage(text, type);
            },
            requestStatus: function() {
                self.webSocketManager.requestSessionStatus();
            }
        });
        view.bind(
            function() { self.pendingSendManager.retract(); },
            function() { self.pendingSendManager.flush(); }
        );
    };

    /**
     * 初始化 AI 工作期間的糾正：回饋送出後，在糾正面板自己的輸入框發送糾正（回饋輸入框維持禁用）
     *
     * 頁面沒有糾正面板元素（舊模板）時不啟用；伺服器不支援時由 serverCapabilities 擋住。
     */
    FeedbackApp.prototype.initializeInterruptManager = function() {
        const feedbackModules = window.MCPFeedback;
        if (!feedbackModules.InterruptManager || !feedbackModules.createInterruptView) {
            console.warn('⚠️ InterruptManager 模組未載入，跳過糾正功能');
            return;
        }
        const view = feedbackModules.createInterruptView();
        if (!view) {
            console.warn('⚠️ 頁面沒有糾正面板的元素，跳過');
            return;
        }

        const self = this;
        const getInput = function() {
            return feedbackModules.Utils.safeQuerySelector('#interruptInput');
        };
        this.interruptManager = new feedbackModules.InterruptManager({
            send: function(message) {
                return self.webSocketManager.send(message);
            },
            view: view,
            getText: function() {
                const input = getInput();
                return input ? input.value : '';
            },
            clearText: function() {
                const input = getInput();
                if (input) {
                    input.value = '';
                }
            },
            notify: function(text, type) {
                feedbackModules.Utils.showMessage(text, type);
            },
            requestStatus: function() {
                self.webSocketManager.requestSessionStatus();
            },
            getImageLimit: function() {
                // 與回饋提交時用的「圖片大小限制」同一個來源（位元組，0 表示不另外限制）
                const limit = self.imageHandler ?
                    self.imageHandler.imageSizeLimit : self.settingsManager.get('imageSizeLimit');
                return Number(limit) || 0;
            }
        });
        view.bind(function() { self.interruptManager.submit(); });
        view.bindImages(function(files) { self.interruptManager.addFiles(files); });
    };

    /**
     * 本次提交要不要留撤回窗口，回傳窗口秒數（0 表示立即送達）
     */
    FeedbackApp.prototype.getRetractWindowSeconds = function(feedbackData) {
        // 頁面沒有倒數條，或伺服器是舊版（沒有告知支援）：立即送達
        if (!this.pendingSendManager || this.serverCapabilities.retract_window !== true) {
            return 0;
        }
        // 自動提交本來就是無人值守的，不留窗口
        if (feedbackData.submission_method === 'auto') {
            return 0;
        }
        // 上限與伺服器端一致（超過會被伺服器當成 0）
        const seconds = Math.floor(Number(this.settingsManager.get('retractWindowSeconds')));
        return seconds > 0 ? Math.min(seconds, 30) : 0;
    };

    /**
     * 撤回後把內容放回輸入區，讓使用者修改後重新提交
     */
    FeedbackApp.prototype.restoreFeedbackDraft = function(draft) {
        const input = window.MCPFeedback.Utils.safeQuerySelector('#combinedFeedbackText');
        if (input) {
            input.value = draft.feedback || '';
        }
        if (this.imageHandler) {
            this.imageHandler.restoreImages(draft.images || []);
        }

        // 提交時停掉了會話超時計時器，撤回後回到等待狀態，要重新啟動
        if (this.settingsManager && this.settingsManager.get('sessionTimeoutEnabled')) {
            this.webSocketManager.updateSessionTimeoutSettings({
                enabled: this.settingsManager.get('sessionTimeoutEnabled'),
                seconds: this.settingsManager.get('sessionTimeoutSeconds')
            });
        }

        this.inFlight = null;
        this.draftNeedsReview = true;
        this.saveDraft();
        if (input) {
            input.focus();
        }
    };

    /**
     * 處理 WebSocket 開啟
     */
    FeedbackApp.prototype.handleWebSocketOpen = function() {
        // WebSocket 打开并不代表服务端仍在等待同一轮回复。get_status 返回后再决定。
        this.awaitingStatus = true;
    };

    FeedbackApp.prototype.onDraftInput = function() {
        // 离线点击后又编辑了内容，取消旧快照的自动补发。
        if (this.pendingSubmission) this.draftNeedsReview = true;
        this.pendingSubmission = null;
        clearTimeout(this.draftTimer);
        this.draftTimer = setTimeout(() => this.saveDraft(), 250);
    };

    FeedbackApp.prototype.saveDraft = function() {
        if (!this.currentSessionId || !this.uiManager) return;
        const constants = window.MCPFeedback.Utils.CONSTANTS;
        if (this.uiManager.getFeedbackState() === constants.FEEDBACK_SUBMITTED) return;
        const input = window.MCPFeedback.Utils.safeQuerySelector('#combinedFeedbackText');
        if (!input) return;
        const draft = { feedback: input.value, images: this.imageHandler ? this.imageHandler.getImages() : [] };
        const key = 'mcp-feedback.draft.' + this.currentSessionId;
        try {
            if (!window.sessionStorage) return;
            if (!draft.feedback && !draft.images.length) {
                window.sessionStorage.removeItem(key);
            } else {
                window.sessionStorage.setItem(key, JSON.stringify(draft));
            }
            this.draftWarning = false;
        } catch (error) {
            // 图片太大时尽量保住文字，避免刷新后误恢复之前的图片。
            try {
                window.sessionStorage.removeItem(key);
                window.sessionStorage.setItem(key, JSON.stringify({ feedback: draft.feedback, images: [] }));
            } catch (storageError) {
                console.warn('Draft storage unavailable', storageError.name);
            }
            if (!this.draftWarning) {
                this.draftWarning = true;
                this.warnDraft('feedback.draftLimit');
            }
        }
    };

    FeedbackApp.prototype.restoreSavedDraft = function() {
        if (!this.currentSessionId) return;
        const input = window.MCPFeedback.Utils.safeQuerySelector('#combinedFeedbackText');
        if (!input || input.value || (this.imageHandler && this.imageHandler.getImages().length)) return;
        try {
            if (!window.sessionStorage) return;
            const draft = JSON.parse(window.sessionStorage.getItem('mcp-feedback.draft.' + this.currentSessionId));
            if (draft && typeof draft.feedback === 'string' && Array.isArray(draft.images)) {
                this.restoreFeedbackDraft(draft);
            }
        } catch (error) {
            console.warn('Draft restore failed', error.name);
        }
    };

    FeedbackApp.prototype.warnDraft = function(key) {
        const utils = window.MCPFeedback.Utils;
        utils.showMessage(window.i18nManager ? window.i18nManager.t(key) : key, utils.CONSTANTS.MESSAGE_WARNING);
    };

    FeedbackApp.prototype.confirmSubmission = function() {
        const sent = this.inFlight;
        this.inFlight = null;
        this.pendingSubmission = null;
        this.draftNeedsReview = false;
        if (sent && !sent.serverRecords && sent.session_id === this.currentSessionId) {
            this.recordUserMessage(sent);
        }
        if (this.currentSessionId) {
            try {
                if (window.sessionStorage) window.sessionStorage.removeItem('mcp-feedback.draft.' + this.currentSessionId);
            } catch (error) {
                console.warn('Draft cleanup failed', error.name);
            }
        }
    };

    FeedbackApp.prototype.rejectSubmission = function(key) {
        this.inFlight = null;
        this.pendingSubmission = null;
        this.draftNeedsReview = true;
        if (this.pendingSendManager) this.pendingSendManager.discardDraft();
        if (this.uiManager) {
            this.uiManager.submitFailed = true;
            this.uiManager.setFeedbackState(window.MCPFeedback.Utils.CONSTANTS.FEEDBACK_WAITING);
        }
        this.saveDraft();
        const utils = window.MCPFeedback.Utils;
        utils.showMessage(window.i18nManager ? window.i18nManager.t(key) : key, utils.CONSTANTS.MESSAGE_ERROR);
        if (this.settingsManager && this.settingsManager.get('sessionTimeoutEnabled')) {
            this.webSocketManager.updateSessionTimeoutSettings({
                enabled: true, seconds: this.settingsManager.get('sessionTimeoutSeconds')
            });
        }
    };

    /**
     * 按接收顺序处理会话快照与提交确认
     */
    FeedbackApp.prototype._originalHandleWebSocketMessage = function(data) {
        console.log('📨 處理 WebSocket 訊息:', data);

        switch (data.type) {
            case 'status_update':
                console.log('狀態更新:', data.status_info);
                this._originalHandleStatusUpdate(data.status_info);
                break;
            case 'session_updated':
                console.log('🔄 收到會話更新訊息:', data.session_info);
                // 處理訊息代碼
                if (data.messageCode && window.i18nManager) {
                    const message = window.i18nManager.t(data.messageCode);
                    window.MCPFeedback.Utils.showMessage(message, window.MCPFeedback.Utils.CONSTANTS.MESSAGE_SUCCESS);
                }
                this._originalHandleSessionUpdated(data);
                break;
            case 'notification':
                if (data.code === 'feedback.sessionChanged') {
                    this.rejectSubmission(data.code);
                    this.awaitingStatus = true;
                    this.webSocketManager.requestSessionStatus();
                    break;
                }
                if (data.session_id && data.session_id !== this.currentSessionId) break;
                if (data.code === 'feedback.invalidImages') {
                    this.rejectSubmission(data.code);
                    break;
                }
                console.log('📢 收到通知:', data);
                // 處理 FEEDBACK_SUBMITTED 通知
                if (data.code === 'session.feedbackSubmitted' || data.code === 'FEEDBACK_SUBMITTED' || data.code === 201) {
                    console.log('✅ 回饋提交成功通知');
                    this.handleFeedbackReceived(data);
                } else if (data.code === 'feedback.alreadySubmitted') {
                    // 伺服器忽略了重複提交：回到已提交狀態並沿用既有提示；
                    // 撤回窗口內則保持倒數狀態，提示由 handleSubmitError 依狀態給出
                    if (!this.pendingSendManager || !this.pendingSendManager.isActive()) {
                        this.uiManager.setFeedbackState(window.MCPFeedback.Utils.CONSTANTS.FEEDBACK_SUBMITTED, this.currentSessionId);
                    }
                    this.handleSubmitError();
                } else if (data.code === 'session.feedbackPending') {
                    // 回饋進入撤回窗口：窗口內伺服器不會把它交給 AI
                    if (this.pendingSendManager) {
                        this.pendingSendManager.enter(data.pending_send);
                    }
                } else if (data.code === 'session.feedbackRetracted') {
                    this.inFlight = null;
                    if (this.pendingSendManager) {
                        this.pendingSendManager.onRetracted(data);
                    }
                } else if (data.code === 'session.feedbackNotPending') {
                    // 按下撤回時窗口剛好結束
                    if (this.pendingSendManager) {
                        this.pendingSendManager.onNotPending();
                    }
                }
                break;
            case 'interrupt_posted':
            case 'interrupt_rejected':
            case 'interrupt_update':
                // AI 工作期間發送糾正的回執與狀態
                if (this.interruptManager) {
                    this.interruptManager.handleMessage(data);
                }
                break;
        }
    };

    /**
     * 会话快照不能延后到下一条提交确认之后处理，否则状态会被旧消息覆盖。
     */
    FeedbackApp.prototype.handleWebSocketMessage = function(data) {
        this._originalHandleWebSocketMessage(data);
    };

    /**
     * 處理 WebSocket 關閉
     */
    FeedbackApp.prototype.handleWebSocketClose = function(event) {
        this.awaitingStatus = true;
        this.saveDraft();

        // 重置回饋狀態，避免卡在處理狀態
        if (this.uiManager && this.uiManager.getFeedbackState() === window.MCPFeedback.Utils.CONSTANTS.FEEDBACK_PROCESSING) {
            console.log('🔄 WebSocket 斷開，重置處理狀態');
            this.uiManager.setFeedbackState(window.MCPFeedback.Utils.CONSTANTS.FEEDBACK_WAITING);
        }
    };

    /**
     * 處理回饋接收
     */
    FeedbackApp.prototype.handleFeedbackReceived = function(data) {
        // 撤回窗口到期或按了「立即送出」：回饋這時才真正送達 AI，先收起倒數條並補記會話歷史
        if (this.pendingSendManager) {
            this.pendingSendManager.onDelivered();
        }

        // 使用 UI 管理器設置狀態
        this.confirmSubmission();
        this.uiManager.feedbackDelivered = this.uiManager.feedbackDelivered || data.feedback_delivered === true;
        this.uiManager.setFeedbackState(window.MCPFeedback.Utils.CONSTANTS.FEEDBACK_SUBMITTED);
        this.uiManager.setLastSubmissionTime(Date.now());

        // AI 開始工作：顯示糾正面板（伺服器不支援糾正時維持原行為）
        if (this.interruptManager && this.serverCapabilities.interrupt === true) {
            this.interruptManager.onFeedbackDelivered();
        }

        // 調用已中斷時提示條要改成「回覆已保存」的說法
        this.renderCallInterruptedBanner();

        // 停止自動提交計時器（如果正在運行）
        if (this.autoSubmitManager && this.autoSubmitManager.isEnabled) {
            console.log('⏸️ 反饋已成功提交，停止自動提交倒數計時器');
            this.autoSubmitManager.stop();
        }

        // 顯示成功訊息
        if (data.messageCode && window.i18nManager) {
            const message = window.i18nManager.t(data.messageCode, data.params);
            window.MCPFeedback.Utils.showMessage(message, window.MCPFeedback.Utils.CONSTANTS.MESSAGE_SUCCESS);
        } else {
            const successMessage = window.i18nManager ? window.i18nManager.t('feedback.submitSuccess') : '回饋提交成功！';
            window.MCPFeedback.Utils.showMessage(data.message || successMessage, window.MCPFeedback.Utils.CONSTANTS.MESSAGE_SUCCESS);
        }

        this.renderDeliveryStatus();

        // 刷新會話列表以顯示最新狀態
        this.refreshSessionList();

        console.log('反饋已提交，頁面保持開啟狀態');
    };

    /**
     * 刷新會話列表以顯示最新狀態
     */
    FeedbackApp.prototype.refreshSessionList = function() {
        // 如果有會話管理器，觸發數據刷新
        if (this.sessionManager && this.sessionManager.dataManager) {
            console.log('🔄 刷新會話列表以顯示最新狀態');
            this.sessionManager.dataManager.loadFromServer();
        } else {
            console.log('⚠️ 會話管理器未初始化，跳過會話列表刷新');
        }
    };

    /**
     * 依 this.callInterrupted / this.resumeOverdue 顯示或隱藏「AI 端調用已中斷」提示條
     *
     * 兩種原因共用同一個提示條：Cursor 取消了調用（callInterrupted），或軟超時返回後
     * AI 一直沒有重新呼叫本工具（resumeOverdue）；兩者同時出現時取消優先，因為它更確定。
     * 已提交（回覆已存進會話）與未提交的提示語不同：前者只需回 Cursor 查看或發一句話，
     * 後者還可以繼續輸入。伺服器沒有帶這兩個欄位（舊版）時等同未中斷，提示條保持隱藏。
     */
    FeedbackApp.prototype.renderCallInterruptedBanner = function() {
        const banner = document.getElementById('callInterruptedBanner');
        if (!banner) {
            return;
        }

        if (!this.callInterrupted && !this.resumeOverdue) {
            banner.style.display = 'none';
            return;
        }

        const submitted = !!this.uiManager &&
            this.uiManager.getFeedbackState() === window.MCPFeedback.Utils.CONSTANTS.FEEDBACK_SUBMITTED;
        const prefix = this.callInterrupted ? 'callInterrupted' : 'resumeOverdue';
        const titleKey = 'feedback.' + prefix + 'Title';
        const detailKey = 'feedback.' + prefix + (submitted ? 'SubmittedDetail' : 'Detail');

        // 同步 data-i18n：切換語言時 applyTranslations 會依當前狀態重新翻譯
        [
            ['callInterruptedTitle', titleKey],
            ['callInterruptedDetail', detailKey]
        ].forEach(function(pair) {
            const element = document.getElementById(pair[0]);
            if (!element) {
                return;
            }
            element.setAttribute('data-i18n', pair[1]);
            if (window.i18nManager) {
                const text = window.i18nManager.t(pair[1]);
                if (text && text !== pair[1]) {
                    element.textContent = text;
                }
            }
        });
        banner.style.display = '';
    };

    /**
     * 處理會話更新（由 _originalHandleWebSocketMessage 呼叫，訊息層已防抖）
     */
    FeedbackApp.prototype._originalHandleSessionUpdated = function(data) {
        console.log('🔄 處理會話更新:', data);
        console.log('🔍 檢查 action 字段:', data.action);
        console.log('🔍 檢查 type 字段:', data.type);

        // 檢查是否是新會話創建的通知
        if (data.action === 'new_session_created' || data.type === 'new_session_created') {
            console.log('🆕 檢測到新會話創建，局部更新頁面內容');

            // 新會話說明 AI 已重新呼叫本工具，撤銷「調用已中斷」與「AI 未續調」提示
            this.callInterrupted = false;
            this.resumeOverdue = false;
            this.renderCallInterruptedBanner();

            // 播放音效通知
            if (this.audioManager) {
                this.audioManager.playNotification();
            }
            
            // 發送瀏覽器通知
            if (this.notificationManager && data.session_info) {
                this.notificationManager.notifyNewSession(
                    data.session_info.session_id,
                    data.session_info.project_directory || data.project_directory
                );
            }

            // 顯示新會話通知
            const defaultMessage = window.i18nManager ? 
                window.i18nManager.t('session.created') : 
                'New MCP session created, page will refresh automatically';
            window.MCPFeedback.Utils.showMessage(
                data.message || defaultMessage,
                window.MCPFeedback.Utils.CONSTANTS.MESSAGE_SUCCESS
            );

        }

        if (data.session_info && data.session_info.session_id) {
            this.selectSession(data.session_info);
            this.refreshPageContent();
            // 新会话通知只含摘要，必须获取完整状态后才能补发或启动自动提交。
            this.awaitingStatus = true;
            this.webSocketManager.requestSessionStatus();
        }
    };

    FeedbackApp.prototype.selectSession = function(info) {
        const changed = this.currentSessionId && this.currentSessionId !== info.session_id;
        if (changed) {
            const otherProject = this.currentProject && info.project_directory &&
                this.currentProject !== info.project_directory;
            const input = window.MCPFeedback.Utils.safeQuerySelector('#combinedFeedbackText');
            const hasDraft = (input && input.value) || (this.imageHandler && this.imageHandler.getImages().length);
            const preserve = hasDraft && (!this.shouldClearFeedbackOnNewSession() || this.inFlight);
            if (preserve) this.saveDraft();
            if (this.autoSubmitManager) this.autoSubmitManager.stop();
            if (this.pendingSendManager) this.pendingSendManager.reset();
            if (this.interruptManager) this.interruptManager.reset();
            this.pendingSubmission = null;
            this.inFlight = null;
            this.draftNeedsReview = !!preserve && !otherProject;
            if (!this.draftNeedsReview) this.clearFeedback();
            if (preserve) this.warnDraft(otherProject ? 'feedback.projectChanged' : 'feedback.sessionChanged');
            if (this.uiManager) {
                this.uiManager.feedbackDelivered = false;
                this.uiManager.submitFailed = false;
                this.uiManager.setFeedbackState(window.MCPFeedback.Utils.CONSTANTS.FEEDBACK_WAITING, info.session_id);
            }
            if (this.settingsManager && this.settingsManager.get('sessionTimeoutEnabled')) {
                this.webSocketManager.updateSessionTimeoutSettings({
                    enabled: true, seconds: this.settingsManager.get('sessionTimeoutSeconds')
                });
            }
        }
        this.currentSessionId = info.session_id;
        this.currentProject = info.project_directory || this.currentProject;
        if (changed && this.draftNeedsReview) this.saveDraft();
        return !!changed;
    };

    /**
     * 先同步会话，再决定离线提交能否接续。
     */
    FeedbackApp.prototype._originalHandleStatusUpdate = function(statusInfo) {
        console.log('📊 處理狀態更新:', statusInfo);

        const sessionId = statusInfo.session_id;
        if (!sessionId) return;
        const reconnecting = this.awaitingStatus;
        if (this.selectSession(statusInfo)) this.refreshPageContent();
        this.awaitingStatus = false;

        // 更新 SessionManager 的狀態資訊
        if (this.sessionManager && this.sessionManager.updateStatusInfo) {
            this.sessionManager.updateStatusInfo(statusInfo);
        }

        // 更新頁面標題顯示會話信息
        if (statusInfo.project_directory) {
            const projectName = statusInfo.project_directory.split(/[/\\]/).pop();
            document.title = 'MCP Feedback - ' + projectName;
        }

        // 刷新會話列表以顯示最新狀態
        this.refreshSessionList();

        // 能力協商：舊版伺服器沒有 capabilities，視為不支援撤回窗口與糾正
        this.serverCapabilities = statusInfo.capabilities || {};

        // 撤回窗口：伺服器還扣留著回饋（重新整理、斷線重連後）就恢復倒數條。
        // 這段時間伺服器狀態仍是 waiting，但回饋其實已經提交，不能當成「等待使用者回饋」
        const holdingFeedback = !!this.pendingSendManager && this.pendingSendManager.syncFromStatus(statusInfo);

        // 重新整理後本地回饋狀態會重設成等待中：伺服器端已收過回饋就回到已提交，擋住再次送出
        if (this.uiManager && (statusInfo.status === 'feedback_submitted' || statusInfo.status === 'completed')) {
            this.confirmSubmission();
            this.uiManager.feedbackDelivered = this.uiManager.feedbackDelivered || statusInfo.feedback_delivered === true;
            this.uiManager.setFeedbackState(window.MCPFeedback.Utils.CONSTANTS.FEEDBACK_SUBMITTED, sessionId);
        }

        // AI 工作期間的糾正面板與列表，在回饋狀態同步完之後依伺服器狀態校正
        if (this.interruptManager) {
            this.interruptManager.syncFromStatus(statusInfo);
        }

        // Cursor 取消了 AI 端調用時，伺服器會帶上 call_interrupted；軟超時返回後 AI 遲遲沒有
        // 重新呼叫時帶上 resume_overdue。舊版伺服器沒有這兩個欄位，視為未中斷
        this.callInterrupted = statusInfo.call_interrupted === true;
        this.resumeOverdue = statusInfo.resume_overdue === true;
        this.renderCallInterruptedBanner();

        // 根據服務器狀態更新消息顯示
        switch (statusInfo.status) {
            case 'feedback_submitted':
                this.renderDeliveryStatus();
                break;
            case 'waiting':
                if (holdingFeedback) {
                    // 回饋已提交、正在撤回窗口內：倒數條已說明狀態，也不能啟動自動提交
                    break;
                }
                if (reconnecting && this.inFlight) {
                    // 断线前已发出，但重连后服务端仍等待输入，保留草稿供用户确认重试。
                    this.rejectSubmission('feedback.sendFailed');
                    break;
                }
                if (this.inFlight) break;
                if (reconnecting) this.restoreSavedDraft();
                if (this.pendingSubmission) {
                    const queued = this.pendingSubmission;
                    this.pendingSubmission = null;
                    if (queued.session_id === sessionId && this.canSubmitFeedback()) {
                        this.submitFeedbackInternal(queued);
                    }
                    break;
                }
                const waitingMessage = window.i18nManager ? window.i18nManager.t('feedback.waitingForUser') : '等待使用者回饋...';
                this.updateSummaryStatus(waitingMessage);

                // 檢查並啟動自動提交（如果條件滿足）
                const self = this;
                setTimeout(function() {
                    self.checkAndStartAutoSubmit();
                }, 100);
                break;
            case 'completed':
                const completedMessage = window.i18nManager ? window.i18nManager.t('feedback.completed') : '會話已完成';
                this.updateSummaryStatus(completedMessage);
                break;
        }
    };

    /**
     * 提交回饋；submissionMethod 是 'auto'（自動提交倒數到期）或預設的 'manual'
     */
    FeedbackApp.prototype.submitFeedback = function(submissionMethod) {
        console.log('📤 嘗試提交回饋...');

        // 檢查是否可以提交回饋
        if (!this.canSubmitFeedback()) {
            console.log('⚠️ 無法提交回饋');
            this.handleSubmitError(submissionMethod);
            return;
        }

        // 收集回饋數據並提交
        const feedbackData = this.collectFeedbackData(submissionMethod);
        if (!feedbackData) {
            return;
        }

        this.submitFeedbackInternal(feedbackData);
    };

    /**
     * 檢查是否可以提交回饋
     */
    FeedbackApp.prototype.canSubmitFeedback = function() {
        // 已提交、處理中或在撤回窗口內就不再送：等待端只會讀第一次的回饋（伺服器端也會忽略重複提交）
        const feedbackState = this.uiManager ? this.uiManager.getFeedbackState() : null;
        if (feedbackState === window.MCPFeedback.Utils.CONSTANTS.FEEDBACK_SUBMITTED ||
            feedbackState === window.MCPFeedback.Utils.CONSTANTS.FEEDBACK_PROCESSING ||
            feedbackState === window.MCPFeedback.Utils.CONSTANTS.FEEDBACK_PENDING_SEND) {
            return false;
        }

        const wsReady = !this.awaitingStatus && this.webSocketManager && this.webSocketManager.isReady();

        console.log('🔍 提交檢查:', {
            wsReady: wsReady,
            sessionId: this.currentSessionId
        });

        return wsReady;
    };

    /**
     * 處理提交錯誤
     */
    FeedbackApp.prototype.handleSubmitError = function(submissionMethod) {
        const feedbackState = this.uiManager ? this.uiManager.getFeedbackState() : null;

        if (feedbackState === window.MCPFeedback.Utils.CONSTANTS.FEEDBACK_SUBMITTED) {
            const submittedWarning = window.i18nManager ? window.i18nManager.t('feedback.alreadySubmitted') : '回饋已提交，請等待下次 MCP 呼叫';
            window.MCPFeedback.Utils.showMessage(submittedWarning, window.MCPFeedback.Utils.CONSTANTS.MESSAGE_WARNING);
        } else if (feedbackState === window.MCPFeedback.Utils.CONSTANTS.FEEDBACK_PROCESSING) {
            const processingWarning = window.i18nManager ? window.i18nManager.t('feedback.processingFeedback') : '正在處理中，請稍候';
            window.MCPFeedback.Utils.showMessage(processingWarning, window.MCPFeedback.Utils.CONSTANTS.MESSAGE_WARNING);
        } else if (feedbackState === window.MCPFeedback.Utils.CONSTANTS.FEEDBACK_PENDING_SEND) {
            const pendingWarning = window.i18nManager ? window.i18nManager.t('pendingSend.alreadyPending') : '回饋正在等待送出，要修改請先點「撤回修改」';
            window.MCPFeedback.Utils.showMessage(pendingWarning, window.MCPFeedback.Utils.CONSTANTS.MESSAGE_WARNING);
        } else if (this.awaitingStatus || !this.webSocketManager || !this.webSocketManager.isReady()) {
            // 收集回饋數據，等待連接就緒後提交
            const feedbackData = this.collectFeedbackData(submissionMethod);
            if (feedbackData) {
                this.pendingSubmission = feedbackData;
                this.saveDraft();
                const connectingMessage = window.i18nManager ? window.i18nManager.t('feedback.connectingMessage') : 'WebSocket 連線中，回饋將在連線就緒後自動提交...';
                window.MCPFeedback.Utils.showMessage(connectingMessage, window.MCPFeedback.Utils.CONSTANTS.MESSAGE_INFO);
            }
        } else {
            const invalidStateMessage = window.i18nManager ? window.i18nManager.t('feedback.invalidState') : '目前狀態不允許提交';
            window.MCPFeedback.Utils.showMessage(invalidStateMessage + ': ' + feedbackState, window.MCPFeedback.Utils.CONSTANTS.MESSAGE_WARNING);
        }
    };

    /**
     * 收集回饋數據
     */
    FeedbackApp.prototype.collectFeedbackData = function(submissionMethod) {
        // 獲取合併模式的回饋內容
        let feedback = '';
        const combinedFeedbackInput = window.MCPFeedback.Utils.safeQuerySelector('#combinedFeedbackText');
        feedback = combinedFeedbackInput ? combinedFeedbackInput.value.trim() : '';

        const images = this.imageHandler ? this.imageHandler.getImages() : [];

        if (!feedback && images.length === 0) {
            const message = window.i18nManager ? 
                window.i18nManager.t('feedback.provideTextOrImage', '請提供回饋文字或上傳圖片') : 
                '請提供回饋文字或上傳圖片';
            window.MCPFeedback.Utils.showMessage(message, window.MCPFeedback.Utils.CONSTANTS.MESSAGE_WARNING);
            return null;
        }

        return {
            session_id: this.currentSessionId,
            feedback: feedback,
            images: images,
            settings: {
                image_size_limit: this.imageHandler ? this.imageHandler.imageSizeLimit : 0,
                enable_base64_detail: this.imageHandler ? this.imageHandler.enableBase64Detail : false
            },
            // 记录本次提交方式，自动提交不进入撤回窗口
            submission_method: submissionMethod === 'auto' ? 'auto' : 'manual'
        };
    };

    /**
     * 內部提交回饋方法
     */
    FeedbackApp.prototype.submitFeedbackInternal = function(feedbackData) {
        if (feedbackData.session_id && feedbackData.session_id !== this.currentSessionId) {
            this.rejectSubmission('feedback.sessionChanged');
            return;
        }

        // 撤回窗口秒數；0 表示立即送達（功能未啟用、伺服器不支援或自動提交）
        const retractWindow = this.getRetractWindowSeconds(feedbackData);

        try {
            this.pendingSubmission = null;
            this.draftNeedsReview = false;
            this.saveDraft();
            this.inFlight = {
                ...feedbackData,
                session_id: feedbackData.session_id || this.currentSessionId,
                serverRecords: this.serverCapabilities.feedback_history === true
            };
            if (retractWindow > 0) this.pendingSendManager.stashDraft(feedbackData);
            if (this.uiManager) this.uiManager.submitFailed = false;

            // 2. 設置處理狀態
            if (this.uiManager) {
                this.uiManager.setFeedbackState(window.MCPFeedback.Utils.CONSTANTS.FEEDBACK_PROCESSING);
            }

            // 停止自動提交計時器（如果正在運行）
            if (this.autoSubmitManager && this.autoSubmitManager.isEnabled) {
                console.log('⏸️ 手動提交反饋，停止自動提交倒數計時器');
                this.autoSubmitManager.stop();
            }
            
            // 停止會話超時計時器
            if (this.webSocketManager) {
                console.log('⏸️ 提交反饋，停止會話超時計時器');
                this.webSocketManager.stopSessionTimeout();
            }

            // 3. 發送回饋到 AI 助手
            const message = {
                type: 'submit_feedback',
                session_id: this.inFlight.session_id,
                submission_method: feedbackData.submission_method,
                feedback: feedbackData.feedback,
                images: feedbackData.images,
                settings: feedbackData.settings
            };
            const history = this.sessionManager && this.sessionManager.dataManager;
            if (this.inFlight.serverRecords) {
                message.recording = history && history.isUserMessageRecordingEnabled() ?
                    history.getUserMessagePrivacyLevel() : 'disabled';
            }
            if (retractWindow > 0) {
                message.retract_window = retractWindow;
            }
            const success = this.webSocketManager.send(message);

            if (success) {
                // 重置表單狀態；文字與圖片都先留著，等下一個會話開始時才由 clearFeedback 一併清掉
                if (this.uiManager) {
                    this.uiManager.resetFeedbackForm(false);  // false 表示不清空文字
                }
                console.log('📤 回饋已發送，等待服務器確認...');
            } else {
                throw new Error('WebSocket 傳送失敗');
            }

        } catch (error) {
            console.error('❌ 發送回饋失敗:', error);
            this.rejectSubmission('feedback.sendFailed');
        }
    };

    /**
     * 記錄用戶訊息到會話歷史
     */
    FeedbackApp.prototype.recordUserMessage = function(feedbackData) {
        console.log('📝 記錄用戶訊息到會話歷史...');

        try {
            // 檢查是否有會話管理器
            if (!this.sessionManager || !this.sessionManager.dataManager) {
                console.warn('📝 會話管理器未初始化，跳過用戶訊息記錄');
                return;
            }

            // 提交方式看這次提交是誰觸發的；倒數計時器在跑不代表這次是自動提交
            const submissionMethod = feedbackData.submission_method || 'manual';

            // 建立訊息記錄資料
            const messageData = {
                content: feedbackData.feedback || '',
                images: feedbackData.images || [],
                submission_method: submissionMethod
            };

            // 記錄到會話歷史
            const success = this.sessionManager.dataManager.addUserMessage(messageData);

            if (success) {
                console.log('📝 用戶訊息已記錄到會話歷史');
            } else {
                console.log('📝 用戶訊息記錄被跳過（可能因隱私設定或其他原因）');
            }

        } catch (error) {
            console.error('❌ 記錄用戶訊息失敗:', error);
            // 不影響主要功能，只記錄錯誤
        }
    };

    /**
     * 新會話到來時是否要清空回饋表單
     *
     * 上一輪回饋已送出（或正在送出、在撤回窗口內）時，輸入框裡留的是已送出的內容，要清掉；
     * 還在等待狀態表示使用者可能寫到一半，AI 重試呼叫產生的新會話不能把草稿洗掉。
     */
    FeedbackApp.prototype.shouldClearFeedbackOnNewSession = function() {
        const state = this.uiManager ? this.uiManager.getFeedbackState() : null;
        const constants = window.MCPFeedback.Utils.CONSTANTS;
        return state === constants.FEEDBACK_SUBMITTED || state === constants.FEEDBACK_PROCESSING ||
            state === constants.FEEDBACK_PENDING_SEND;
    };

    /**
     * 清空回饋內容
     */
    FeedbackApp.prototype.clearFeedback = function() {
        console.log('🧹 清空回饋內容...');

        // 使用 UI 管理器重置表單，並清空文字
        if (this.uiManager) {
            this.uiManager.resetFeedbackForm(true);  // 傳入 true 表示要清空文字
        }

        // 清空圖片數據
        if (this.imageHandler) {
            this.imageHandler.clearImages();
        }

        console.log('✅ 回饋內容清空完成');
    };

    /**
     * 複製用戶回饋內容
     */
    FeedbackApp.prototype.copyUserFeedback = function() {
        console.log('📋 複製用戶回饋內容...');

        const feedbackInput = window.MCPFeedback.Utils.safeQuerySelector('#combinedFeedbackText');
        if (!feedbackInput || !feedbackInput.value.trim()) {
            window.MCPFeedback.Utils.showMessage(
                window.i18nManager ? window.i18nManager.t('feedback.noContent') : '沒有可複製的內容',
                window.MCPFeedback.Utils.CONSTANTS.MESSAGE_WARNING
            );
            return;
        }

        const textContent = feedbackInput.value;

        // 複製到剪貼板
        navigator.clipboard.writeText(textContent)
            .then(function() {
                console.log('✅ 內容已複製到剪貼板');
                window.MCPFeedback.Utils.showMessage(
                    window.i18nManager ? window.i18nManager.t('feedback.copySuccess') : '內容已複製到剪貼簿',
                    window.MCPFeedback.Utils.CONSTANTS.MESSAGE_SUCCESS
                );
            })
            .catch(function(err) {
                console.error('❌ 複製失敗:', err);
                // 降級方案：使用舊的複製方法
                const textarea = document.createElement('textarea');
                textarea.value = textContent;
                textarea.style.position = 'fixed';
                textarea.style.left = '-999999px';
                document.body.appendChild(textarea);
                textarea.select();
                try {
                    document.execCommand('copy');
                    window.MCPFeedback.Utils.showMessage(
                        window.i18nManager ? window.i18nManager.t('feedback.copySuccess') : '內容已複製到剪貼簿',
                        window.MCPFeedback.Utils.CONSTANTS.MESSAGE_SUCCESS
                    );
                } catch (error) {
                    window.MCPFeedback.Utils.showMessage(
                        window.i18nManager ? window.i18nManager.t('feedback.copyFailed') : '複製失敗',
                        window.MCPFeedback.Utils.CONSTANTS.MESSAGE_ERROR
                    );
                }
                document.body.removeChild(textarea);
            });
    };

    /**
     * 取消回饋
     */
    FeedbackApp.prototype.cancelFeedback = function() {
        console.log('❌ 取消回饋');
        this.clearFeedback();
    };

    /**
     * 聚焦到輸入框 (Ctrl+I 快捷鍵)
     */
    FeedbackApp.prototype.focusInput = function() {
        console.log('🎯 執行聚焦輸入框...');

        // 聚焦到合併模式的輸入框
        const targetInput = window.MCPFeedback.Utils.safeQuerySelector('#combinedFeedbackText');

        // 確保在工作區分頁
        if (this.uiManager && this.uiManager.getCurrentTab() !== 'combined') {
            this.uiManager.switchTab('combined');
        }

        if (targetInput) {
            // 聚焦並滾動到可見區域
            targetInput.focus();
            targetInput.scrollIntoView({
                behavior: 'smooth',
                block: 'center'
            });

            console.log('✅ 已聚焦到輸入框');
        } else {
            console.warn('⚠️ 未找到目標輸入框');
        }
    };

    /**
     * 更新摘要狀態
     */
    FeedbackApp.prototype.renderDeliveryStatus = function() {
        const key = this.uiManager.feedbackDelivered ? 'feedback.pickedUp' : 'feedback.awaitingPickup';
        this.updateSummaryStatus(window.i18nManager ? window.i18nManager.t(key) : key);
    };

    FeedbackApp.prototype.updateSummaryStatus = function(message) {
        const summaryElements = document.querySelectorAll('.ai-summary-content');
        summaryElements.forEach(function(element) {
            element.innerHTML = '<div style="padding: 16px; background: var(--success-color); color: white; border-radius: 6px; text-align: center;">✅ ' + message + '</div>';
        });
    };

    /**
     * 處理會話更新（來自自動刷新）
     */
    FeedbackApp.prototype.handleSessionUpdate = function(sessionData) {
        console.log('🔄 處理自動檢測到的會話更新:', sessionData);

        // 只更新當前會話 ID，不管理狀態
        this.selectSession(sessionData);
        this.awaitingStatus = true;
        this.webSocketManager.requestSessionStatus();

        // 局部更新頁面內容
        this.refreshPageContent();
    };

    /**
     * 刷新頁面內容
     */
    FeedbackApp.prototype.refreshPageContent = function() {
        console.log('🔄 局部更新頁面內容...');

        const self = this;

        // 新會話進來時，會話管理頁的當前會話卡片也要換成伺服器上的新會話
        this.refreshSessionList();

        fetch('/api/current-session')
            .then(function(response) {
                if (!response.ok) {
                    throw new Error('API 請求失敗: ' + response.status);
                }
                return response.json();
            })
            .then(function(sessionData) {
                console.log('📥 獲取到最新會話資料:', sessionData);

                // 旧 HTTP 响应不能覆盖新会话的摘要，提交状态只由 WebSocket 更新。
                if (sessionData.session_id !== self.currentSessionId) return;

                // 更新 AI 摘要內容
                if (self.uiManager) {
                    // console.log('🔧 準備更新 AI 摘要內容，summary 長度:', sessionData.summary ? sessionData.summary.length : 'undefined');
                    self.uiManager.updateAISummaryContent(sessionData.summary);
                    self.uiManager.updateStatusIndicator();
                }

                // 更新頁面標題
                if (sessionData.project_directory) {
                    const projectName = sessionData.project_directory.split(/[/\\]/).pop();
                    document.title = 'MCP Feedback - ' + projectName;
                }

                console.log('✅ 局部更新完成');
            })
            .catch(function(error) {
                console.error('❌ 局部更新失敗:', error);
                const updateFailedMessage = window.i18nManager ? window.i18nManager.t('app.updateFailed') : '更新內容失敗，請手動重新整理頁面以查看新的 AI 工作摘要';
                window.MCPFeedback.Utils.showMessage(updateFailedMessage, window.MCPFeedback.Utils.CONSTANTS.MESSAGE_WARNING);
            });
    };

    /**
     * 初始化自動提交管理器
     */
    FeedbackApp.prototype.initializeAutoSubmitManager = function() {
        console.log('⏰ 初始化自動提交管理器...');

        try {
            const self = this;

            // 創建自動提交管理器
            this.autoSubmitManager = {
                countdown: null,
                isEnabled: false,
                currentPromptId: null,
                // 倒數是為哪個會話、多少秒啟動的，用來判斷重複的狀態推送要不要重置倒數
                currentSessionId: null,
                currentTimeoutSeconds: null,

                // 啟動自動提交
                start: function(timeoutSeconds, promptId) {
                    this.stop(); // 先停止現有的倒數計時

                    this.isEnabled = true;
                    this.currentPromptId = promptId;
                    this.currentSessionId = self.currentSessionId;
                    this.currentTimeoutSeconds = timeoutSeconds;

                    // 顯示倒數計時器
                    self.showCountdownDisplay();

                    // 創建倒數計時器
                    this.countdown = window.MCPFeedback.Utils.Time.createAutoSubmitCountdown(
                        timeoutSeconds,
                        function(remainingTime, isCompleted) {
                            // 更新倒數計時顯示
                            self.updateCountdownDisplay(remainingTime);
                        },
                        function() {
                            // 時間到，自動提交
                            self.performAutoSubmit();
                        }
                    );

                    this.countdown.start();
                    console.log('⏰ 自動提交倒數計時已啟動:', timeoutSeconds + '秒');
                },

                // 停止自動提交
                stop: function() {
                    if (this.countdown) {
                        this.countdown.stop();
                        this.countdown = null;
                    }

                    this.isEnabled = false;
                    this.currentPromptId = null;
                    this.currentSessionId = null;
                    this.currentTimeoutSeconds = null;

                    // 隱藏倒數計時器
                    self.hideCountdownDisplay();

                    console.log('⏸️ 自動提交倒數計時已停止');
                },

                // 倒數是否已經在為同一個會話、同一個提示詞、同一個時長進行（暫停中也算；已走完的不算）
                isCountingFor: function(timeoutSeconds, promptId, sessionId) {
                    return !!this.countdown && !this.countdown.isCompleted() &&
                        this.currentSessionId === sessionId &&
                        this.currentPromptId === promptId &&
                        Number(this.currentTimeoutSeconds) === Number(timeoutSeconds);
                },

                // 暫停倒數計時
                pause: function() {
                    if (this.countdown && this.countdown.pause) {
                        this.countdown.pause();
                        self.updateCountdownPauseState(true);
                        console.log('⏸ 自動提交倒數計時已暫停');
                    }
                },

                // 恢復倒數計時
                resume: function() {
                    if (this.countdown && this.countdown.resume) {
                        this.countdown.resume();
                        self.updateCountdownPauseState(false);
                        console.log('▶ 自動提交倒數計時已恢復');
                    }
                },

                // 切換暫停/恢復狀態
                togglePause: function() {
                    if (!this.countdown) return;
                    
                    if (this.countdown.isPaused()) {
                        this.resume();
                    } else {
                        this.pause();
                    }
                }
            };

            console.log('✅ 自動提交管理器初始化完成');

        } catch (error) {
            console.error('❌ 自動提交管理器初始化失敗:', error);
        }
    };

    /**
     * 檢查並啟動自動提交（原始版本，供防抖使用）
     */
    FeedbackApp.prototype._originalCheckAndStartAutoSubmit = function() {
        // 減少重複日誌：只在首次檢查或條件變化時記錄
        if (!this._lastAutoSubmitCheck || Date.now() - this._lastAutoSubmitCheck > 1000) {
            console.log('🔍 檢查自動提交條件...');
            this._lastAutoSubmitCheck = Date.now();
        }

        if (!this.autoSubmitManager || !this.settingsManager || !this.promptManager) {
            console.log('⚠️ 自動提交管理器、設定管理器或提示詞管理器未初始化');
            return;
        }

        // 檢查自動提交是否已啟用
        const autoSubmitEnabled = this.settingsManager.get('autoSubmitEnabled');
        const autoSubmitPromptId = this.settingsManager.get('autoSubmitPromptId');
        const autoSubmitTimeout = this.settingsManager.get('autoSubmitTimeout');

        console.log('🔍 自動提交設定檢查:', {
            enabled: autoSubmitEnabled,
            promptId: autoSubmitPromptId,
            timeout: autoSubmitTimeout
        });

        // 雙重檢查：設定中的 promptId 和提示詞的 isAutoSubmit 狀態
        let validAutoSubmitPrompt = null;
        if (autoSubmitPromptId) {
            const prompt = this.promptManager.getPromptById(autoSubmitPromptId);
            if (prompt && prompt.isAutoSubmit) {
                validAutoSubmitPrompt = prompt;
            } else {
                console.log('⚠️ 自動提交提示詞驗證失敗:', {
                    promptExists: !!prompt,
                    isAutoSubmit: prompt ? prompt.isAutoSubmit : false,
                    reason: !prompt ? '提示詞不存在' : '提示詞未標記為自動提交'
                });
                // 只清空無效的 promptId，保留用戶的 autoSubmitEnabled 設定
                // 這樣避免因為提示詞問題而強制關閉用戶的自動提交偏好
                this.settingsManager.set('autoSubmitPromptId', null);
                console.log('🔧 已清空無效的 autoSubmitPromptId，保留 autoSubmitEnabled 設定:', autoSubmitEnabled);
            }
        }

        // 檢查當前狀態是否為等待回饋
        const currentState = this.uiManager ? this.uiManager.getFeedbackState() : null;
        const isWaitingForFeedback = currentState === window.MCPFeedback.Utils.CONSTANTS.FEEDBACK_WAITING;

        console.log('🔍 當前回饋狀態:', currentState, '是否等待回饋:', isWaitingForFeedback);

        // 如果所有條件都滿足，啟動自動提交
        if (autoSubmitEnabled && validAutoSubmitPrompt && autoSubmitTimeout && isWaitingForFeedback &&
            !this.awaitingStatus && !this.draftNeedsReview && !this.pendingSubmission) {
            // 同一會話重複的 waiting 狀態推送也會走到這裡：WebSocket 重連、Cursor 取消調用或軟超時後
            // 沒人接續時伺服器每個心跳的補發。倒數已在為同一會話、同一提示詞、同一時長進行就要保留——
            // 重啟會讓倒數歸零重來，狀態被反覆推送時永遠到不了 0；使用者暫停中的倒數也不該被悄悄重置
            if (this.autoSubmitManager.isCountingFor(autoSubmitTimeout, autoSubmitPromptId, this.currentSessionId)) {
                return;
            }
            console.log('✅ 自動提交條件滿足，啟動倒數計時器');
            this.autoSubmitManager.start(autoSubmitTimeout, autoSubmitPromptId);
            this.updateAutoSubmitStatus('enabled', autoSubmitTimeout);
        } else {
            console.log('❌ 自動提交條件不滿足，停止倒數計時器');
            this.autoSubmitManager.stop();
            this.updateAutoSubmitStatus('disabled');
        }
    };

    /**
     * 檢查並啟動自動提交（防抖版本）
     */
    FeedbackApp.prototype.checkAndStartAutoSubmit = function() {
        if (this._debouncedCheckAndStartAutoSubmit) {
            this._debouncedCheckAndStartAutoSubmit();
        } else {
            // 回退到原始方法（防抖未初始化時）
            this._originalCheckAndStartAutoSubmit();
        }
    };

    /**
     * 處理自動提交狀態變更
     */
    FeedbackApp.prototype.handleAutoSubmitStateChange = function(enabled, settings) {
        console.log('⏰ 處理自動提交狀態變更:', enabled, settings);

        if (!this.autoSubmitManager) {
            console.warn('⚠️ 自動提交管理器未初始化');
            return;
        }

        if (enabled && settings.promptId && settings.timeout) {
            // 檢查當前狀態是否適合啟動自動提交
            const currentState = this.uiManager ? this.uiManager.getFeedbackState() : null;
            const isWaitingForFeedback = currentState === window.MCPFeedback.Utils.CONSTANTS.FEEDBACK_WAITING;

            if (isWaitingForFeedback && !this.awaitingStatus && !this.draftNeedsReview && !this.pendingSubmission) {
                // 啟動自動提交
                this.autoSubmitManager.start(settings.timeout, settings.promptId);
                this.updateAutoSubmitStatus('enabled', settings.timeout);
                console.log('⏰ 自動提交已啟動（設定變更觸發）');
            } else {
                // 只更新狀態顯示，不啟動倒數計時器
                this.updateAutoSubmitStatus('enabled', settings.timeout);
                console.log('⏰ 自動提交設定已啟用，等待適當時機啟動');
            }
        } else {
            // 停止自動提交
            this.autoSubmitManager.stop();
            this.updateAutoSubmitStatus('disabled');
            console.log('⏸️ 自動提交已停用（設定變更觸發）');
        }
    };

    /**
     * 執行自動提交
     */
    FeedbackApp.prototype.performAutoSubmit = function() {
        if (this.awaitingStatus || this.draftNeedsReview || this.pendingSubmission || this.inFlight) {
            if (this.autoSubmitManager) this.autoSubmitManager.stop();
            return;
        }
        console.log('⏰ 執行自動提交...');

        if (!this.autoSubmitManager || !this.promptManager || !this.settingsManager) {
            console.error('❌ 自動提交管理器、提示詞管理器或設定管理器未初始化');
            this.autoSubmitManager && this.autoSubmitManager.stop();
            return;
        }

        const promptId = this.autoSubmitManager.currentPromptId;
        const autoSubmitPromptId = this.settingsManager.get('autoSubmitPromptId');

        // 雙重檢查：確保 promptId 有效且與設定一致
        if (!promptId || !autoSubmitPromptId || promptId !== autoSubmitPromptId) {
            console.error('❌ 自動提交提示詞 ID 不一致或為空:', {
                currentPromptId: promptId,
                settingsPromptId: autoSubmitPromptId
            });
            this.pauseAutoSubmit('autoSubmit.promptIdMismatch', '提示詞 ID 不一致');
            return;
        }

        const prompt = this.promptManager.getPromptById(promptId);

        if (!prompt) {
            console.error('❌ 找不到自動提交提示詞:', promptId);
            this.pauseAutoSubmit('prompts.management.notFound', '找不到指定的提示詞');
            return;
        }

        // 檢查提示詞的 isAutoSubmit 狀態
        if (!prompt.isAutoSubmit) {
            console.error('❌ 提示詞不是自動提交狀態:', prompt.name);
            this.pauseAutoSubmit('autoSubmit.promptNotAutoSubmit', '提示詞不是自動提交狀態');
            return;
        }

        // 設定提示詞內容到回饋輸入框
        const feedbackInput = window.MCPFeedback.Utils.safeQuerySelector('#combinedFeedbackText');
        if (feedbackInput) {
            feedbackInput.value = prompt.content;
        }

        // 顯示自動提交訊息
        const message = window.i18nManager ?
            window.i18nManager.t('autoSubmit.executing', '正在執行自動提交...') :
            '正在執行自動提交...';
        window.MCPFeedback.Utils.showMessage(message, window.MCPFeedback.Utils.CONSTANTS.MESSAGE_INFO);

        // 執行提交
        this.submitFeedback('auto');

        // 更新提示詞使用記錄
        this.promptManager.usePrompt(promptId);

        // 停止自動提交
        this.autoSubmitManager.stop();
    };

    /**
     * 暫停自動提交功能（當檢查失敗時）；reasonKey 是原因的翻譯 key，fallback 是 i18n 未載入時的繁中原因
     */
    FeedbackApp.prototype.pauseAutoSubmit = function(reasonKey, fallback) {
        console.error('⏸️ 暫停自動提交功能，原因:', reasonKey);

        // 停止倒數計時器
        if (this.autoSubmitManager) {
            this.autoSubmitManager.stop();
        }

        // 清空自動提交設定
        if (this.settingsManager) {
            this.settingsManager.set('autoSubmitEnabled', false);
            this.settingsManager.set('autoSubmitPromptId', null);
        }

        // 清空所有提示詞的自動提交標記
        if (this.promptManager) {
            this.promptManager.clearAutoSubmitPrompt();
        }

        // 更新 UI 狀態
        this.updateAutoSubmitStatus('disabled');

        // 顯示錯誤訊息
        const message = window.i18nManager ?
            window.i18nManager.t('autoSubmit.paused', { reason: window.i18nManager.t(reasonKey, fallback) }) :
            '自動提交已暫停：' + fallback;
        window.MCPFeedback.Utils.showMessage(message, window.MCPFeedback.Utils.CONSTANTS.MESSAGE_ERROR);
    };

    /**
     * 顯示倒數計時器
     */
    FeedbackApp.prototype.showCountdownDisplay = function() {
        const countdownDisplay = document.getElementById('countdownDisplay');

        if (countdownDisplay) {
            countdownDisplay.style.display = 'flex';
        }
    };

    /**
     * 隱藏倒數計時器
     */
    FeedbackApp.prototype.hideCountdownDisplay = function() {
        const countdownDisplay = document.getElementById('countdownDisplay');

        if (countdownDisplay) {
            countdownDisplay.style.display = 'none';
            // 重置暫停狀態
            this.updateCountdownPauseState(false);
        }
    };

    /**
     * 更新倒數計時顯示
     */
    FeedbackApp.prototype.updateCountdownDisplay = function(remainingSeconds) {
        const countdownTimer = document.getElementById('countdownTimer');

        const formattedTime = window.MCPFeedback.Utils.Time.formatAutoSubmitCountdown(remainingSeconds);

        // 更新倒數計時器
        if (countdownTimer) {
            countdownTimer.textContent = formattedTime;

            // 根據剩餘時間調整樣式
            countdownTimer.className = 'countdown-timer';
            if (remainingSeconds <= 10) {
                countdownTimer.classList.add('danger');
            } else if (remainingSeconds <= 30) {
                countdownTimer.classList.add('warning');
            }
        }
    };

    /**
     * 更新自動提交狀態顯示
     */
    FeedbackApp.prototype.updateAutoSubmitStatus = function(status, timeout) {
        const statusElement = document.getElementById('autoSubmitStatus');
        if (!statusElement) return;

        const statusIcon = statusElement.querySelector('span:first-child');
        const statusText = statusElement.querySelector('.button-text');

        if (status === 'enabled') {
            // 直接設定 HTML 內容，就像提示詞按鈕一樣
            if (statusIcon) statusIcon.innerHTML = '⏰';
            if (statusText) {
                statusText.textContent = window.i18nManager ?
                    window.i18nManager.t('autoSubmit.enabledWithTimeout', { seconds: timeout }) :
                    '已啟用 (' + timeout + '秒)';
            }
            statusElement.className = 'auto-submit-status-btn enabled';
            // 切換語言時 i18nManager 依 enabled／disabled 與這個秒數重繪狀態文字
            statusElement.dataset.timeout = timeout;
        } else {
            // 直接設定 HTML 內容，就像提示詞按鈕一樣
            if (statusIcon) statusIcon.innerHTML = '⏸️';
            if (statusText) {
                const disabledText = window.i18nManager ?
                    window.i18nManager.t('autoSubmit.disabled', '已停用') :
                    '已停用';
                statusText.textContent = disabledText;
            }
            statusElement.className = 'auto-submit-status-btn disabled';
        }
    };

    /**
     * 更新倒數計時器暫停狀態
     */
    FeedbackApp.prototype.updateCountdownPauseState = function(isPaused) {
        const countdownDisplay = document.getElementById('countdownDisplay');
        const pauseBtn = document.getElementById('countdownPauseBtn');
        
        if (!countdownDisplay || !pauseBtn) return;
        
        // 更新暫停/恢復圖標
        const pauseIcon = pauseBtn.querySelector('.pause-icon');
        const resumeIcon = pauseBtn.querySelector('.resume-icon');
        
        if (isPaused) {
            countdownDisplay.classList.add('paused');
            if (pauseIcon) pauseIcon.style.display = 'none';
            if (resumeIcon) resumeIcon.style.display = 'inline';
            
            // 更新按鈕的 tooltip
            const resumeTitle = window.i18nManager ?
                window.i18nManager.t('autoSubmit.resumeCountdown', '恢復倒數') :
                '恢復倒數';
            pauseBtn.setAttribute('title', resumeTitle);
            pauseBtn.setAttribute('data-i18n-title', 'autoSubmit.resumeCountdown');
        } else {
            countdownDisplay.classList.remove('paused');
            if (pauseIcon) pauseIcon.style.display = 'inline';
            if (resumeIcon) resumeIcon.style.display = 'none';
            
            // 更新按鈕的 tooltip
            const pauseTitle = window.i18nManager ?
                window.i18nManager.t('autoSubmit.pauseCountdown', '暫停倒數') :
                '暫停倒數';
            pauseBtn.setAttribute('title', pauseTitle);
            pauseBtn.setAttribute('data-i18n-title', 'autoSubmit.pauseCountdown');
        }
    };

    /**
     * 設置用戶活動監聽器（用於重置會話超時）
     */
    FeedbackApp.prototype.setupUserActivityListeners = function() {
        const self = this;
        
        // 定義需要監聽的活動事件
        const activityEvents = ['click', 'keypress', 'mousemove', 'touchstart', 'scroll'];
        
        // 防抖處理，避免過於頻繁地重置計時器
        const resetTimeout = window.MCPFeedback.Utils.DOM.debounce(function() {
            if (self.webSocketManager) {
                self.webSocketManager.resetSessionTimeout();
            }
        }, 5000, false); // 5秒內的連續活動只重置一次
        
        // 為每個事件添加監聽器
        activityEvents.forEach(function(eventType) {
            document.addEventListener(eventType, resetTimeout, { passive: true });
        });
        
        console.log('✅ 用戶活動監聽器已設置');
    };

    /**
     * 清理資源
     */
    FeedbackApp.prototype.cleanup = function() {
        clearTimeout(this.draftTimer);
        console.log('🧹 清理應用程式資源...');

        if (this.autoSubmitManager) {
            this.autoSubmitManager.stop();
        }

        if (this.webSocketManager) {
            this.webSocketManager.close();
        }

        if (this.connectionMonitor) {
            this.connectionMonitor.cleanup();
        }

        if (this.sessionManager) {
            this.sessionManager.cleanup();
        }

        if (this.imageHandler) {
            this.imageHandler.cleanup();
        }

        if (this.textareaHeightManager) {
            this.textareaHeightManager.destroy();
        }

        console.log('✅ 應用程式資源清理完成');
    };

    // 將 FeedbackApp 加入命名空間
    window.MCPFeedback.FeedbackApp = FeedbackApp;

    console.log('✅ FeedbackApp 主模組載入完成');

})();