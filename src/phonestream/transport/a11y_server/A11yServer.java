import java.io.BufferedReader;
import java.io.BufferedWriter;
import java.io.InputStreamReader;
import java.io.OutputStreamWriter;
import java.lang.reflect.Constructor;
import java.lang.reflect.InvocationHandler;
import java.lang.reflect.Method;
import java.lang.reflect.Proxy;
import java.nio.charset.StandardCharsets;
import java.security.MessageDigest;
import java.util.List;
import java.util.concurrent.atomic.AtomicLong;

/**
 * Minimal persistent on-device UiAutomation server for PhoneStream.
 * Runs via `app_process /system/bin A11yServer <socket_name>` with shell UID.
 * Zero APK installation, zero manual accessibility toggle, coexists with other
 * accessibility services via FLAG_DONT_SUPPRESS_ACCESSIBILITY_SERVICES (1).
 */
public final class A11yServer {
    private static final int FLAG_DONT_SUPPRESS_ACCESSIBILITY_SERVICES = 1;
    private static final int MAX_DEPTH = 48;
    private static final int MAX_NODES = 600;
    private static final long IDLE_TIMEOUT_MS = 90_000L;

    private static final AtomicLong EVENT_SEQ = new AtomicLong(0);
    private static final AtomicLong LAST_EVENT_MS = new AtomicLong(0);
    private static final AtomicLong LAST_REQUEST_MS = new AtomicLong(System.currentTimeMillis());
    private static final Object EVENT_LOCK = new Object();
    private static volatile String lastWindowPkg = "";

    private static Object uiAutomation;
    private static Method mGetRoot;
    private static Method mGetWindows;
    private static Method mDisconnect;
    private static Method mWinGetRoot;
    private static Method mWinIsActive;
    private static Method mWinGetType;

    private static Class<?> cRect;
    private static java.lang.reflect.Field fLeft, fTop, fRight, fBottom;
    private static Method mGetText, mGetDesc, mGetViewId, mGetClass, mGetPkg;
    private static Method mGetBounds, mGetChildCount, mGetChild;
    private static Method mIsClickable, mIsCheckable, mIsChecked, mIsEnabled;
    private static Method mIsScrollable, mIsFocused, mIsPassword, mIsVisible, mIsEditable;
    private static Method mRecycle;

    public static void main(String[] args) throws Exception {
        if (args.length < 1) {
            System.err.println("Usage: A11yServer <socket_name>");
            System.exit(2);
        }
        String socketName = args[0];
        BufferedReader stdin = new BufferedReader(new InputStreamReader(System.in, StandardCharsets.UTF_8));
        String token = stdin.readLine();
        if (token == null || token.trim().isEmpty()) {
            System.err.println("Missing auth token on stdin");
            System.exit(2);
        }
        final byte[] expectedToken = token.trim().getBytes(StandardCharsets.UTF_8);

        initUiAutomation();
        initNodeReflection();

        Class<?> cLocalServerSocket = Class.forName("android.net.LocalServerSocket");
        final Object serverSocket = cLocalServerSocket.getConstructor(String.class).newInstance(socketName);
        final Method mAccept = cLocalServerSocket.getMethod("accept");
        final Method mServerClose = cLocalServerSocket.getMethod("close");

        Thread watchdog = new Thread(() -> {
            while (true) {
                try {
                    Thread.sleep(5000L);
                } catch (InterruptedException ignored) {
                    return;
                }
                if (System.currentTimeMillis() - LAST_REQUEST_MS.get() > IDLE_TIMEOUT_MS) {
                    try { mServerClose.invoke(serverSocket); } catch (Throwable ignored) {}
                    try { if (mDisconnect != null) mDisconnect.invoke(uiAutomation); } catch (Throwable ignored) {}
                    System.exit(0);
                }
            }
        }, "ps-a11y-watchdog");
        watchdog.setDaemon(true);
        watchdog.start();

        System.out.println("READY");
        System.out.flush();

        try {
            while (true) {
                final Object client = mAccept.invoke(serverSocket);
                if (client == null) {
                    continue;
                }
                LAST_REQUEST_MS.set(System.currentTimeMillis());
                Thread worker = new Thread(() -> handleClient(client, expectedToken), "ps-a11y-client");
                worker.setDaemon(true);
                worker.start();
            }
        } finally {
            try { mServerClose.invoke(serverSocket); } catch (Throwable ignored) {}
            try { if (mDisconnect != null) mDisconnect.invoke(uiAutomation); } catch (Throwable ignored) {}
        }
    }

    private static void initUiAutomation() throws Exception {
        try {
            Class.forName("android.os.Looper").getMethod("prepareMainLooper").invoke(null);
        } catch (Throwable ignored) {}
        try {
            Class.forName("android.app.ActivityThread").getMethod("systemMain").invoke(null);
        } catch (Throwable ignored) {}

        Class<?> cHandlerThread = Class.forName("android.os.HandlerThread");
        Object ht = cHandlerThread.getConstructor(String.class).newInstance("ps-a11y-ht");
        cHandlerThread.getMethod("start").invoke(ht);
        Object looper = cHandlerThread.getMethod("getLooper").invoke(ht);

        Class<?> cConn = Class.forName("android.app.UiAutomationConnection");
        Class<?> cIConn = Class.forName("android.app.IUiAutomationConnection");
        Object conn = cConn.getConstructor().newInstance();

        Class<?> cUi = Class.forName("android.app.UiAutomation");
        Constructor<?> ctor = cUi.getConstructor(Class.forName("android.os.Looper"), cIConn);
        uiAutomation = ctor.newInstance(looper, conn);

        try {
            cUi.getMethod("connect", int.class).invoke(uiAutomation, FLAG_DONT_SUPPRESS_ACCESSIBILITY_SERVICES);
        } catch (Throwable ignored) {
            cUi.getMethod("connect").invoke(uiAutomation);
        }

        // Request interactive windows and full content retrieval if available.
        try {
            Object info = cUi.getMethod("getServiceInfo").invoke(uiAutomation);
            if (info != null) {
                Class<?> cInfo = info.getClass();
                java.lang.reflect.Field fFlags = cInfo.getField("flags");
                int flags = fFlags.getInt(info);
                // FLAG_RETRIEVE_INTERACTIVE_WINDOWS (64) | FLAG_INCLUDE_NOT_IMPORTANT_VIEWS (2)
                fFlags.setInt(info, flags | 64);
                cUi.getMethod("setServiceInfo", cInfo).invoke(uiAutomation, info);
            }
        } catch (Throwable ignored) {}

        mGetRoot = cUi.getMethod("getRootInActiveWindow");
        try { mGetWindows = cUi.getMethod("getWindows"); } catch (Throwable ignored) {}
        mDisconnect = cUi.getMethod("disconnect");

        try {
            Class<?> cWin = Class.forName("android.view.accessibility.AccessibilityWindowInfo");
            mWinGetRoot = cWin.getMethod("getRoot");
            mWinIsActive = cWin.getMethod("isActive");
            mWinGetType = cWin.getMethod("getType");
        } catch (Throwable ignored) {}

        try {
            Class<?> cListener = Class.forName("android.app.UiAutomation$OnAccessibilityEventListener");
            final Class<?> cEvent = Class.forName("android.view.accessibility.AccessibilityEvent");
            final Method mEventType = cEvent.getMethod("getEventType");
            final Method mEventPkg = cEvent.getMethod("getPackageName");
            Object listener = Proxy.newProxyInstance(
                cListener.getClassLoader(),
                new Class<?>[]{cListener},
                new InvocationHandler() {
                    @Override
                    public Object invoke(Object proxy, Method method, Object[] mArgs) {
                        if ("onAccessibilityEvent".equals(method.getName()) && mArgs != null && mArgs.length == 1 && mArgs[0] != null) {
                            try {
                                int type = (Integer) mEventType.invoke(mArgs[0]);
                                // TYPE_WINDOW_STATE_CHANGED (32), TYPE_WINDOW_CONTENT_CHANGED (2048), TYPE_VIEW_SCROLLED (4096)
                                if (type == 32 || type == 2048 || type == 4096) {
                                    if (type == 32) {
                                        Object pkg = mEventPkg.invoke(mArgs[0]);
                                        if (pkg != null) {
                                            String s = pkg.toString();
                                            if (!s.isEmpty()) {
                                                lastWindowPkg = s;
                                            }
                                        }
                                    }
                                    LAST_EVENT_MS.set(System.currentTimeMillis());
                                    EVENT_SEQ.incrementAndGet();
                                    synchronized (EVENT_LOCK) {
                                        EVENT_LOCK.notifyAll();
                                    }
                                }
                            } catch (Throwable ignored) {}
                        }
                        return null;
                    }
                }
            );
            cUi.getMethod("setOnAccessibilityEventListener", cListener).invoke(uiAutomation, listener);
        } catch (Throwable ignored) {}
    }

    private static void initNodeReflection() throws Exception {
        cRect = Class.forName("android.graphics.Rect");
        fLeft = cRect.getField("left");
        fTop = cRect.getField("top");
        fRight = cRect.getField("right");
        fBottom = cRect.getField("bottom");

        Class<?> cNode = Class.forName("android.view.accessibility.AccessibilityNodeInfo");
        mGetText = cNode.getMethod("getText");
        mGetDesc = cNode.getMethod("getContentDescription");
        mGetViewId = cNode.getMethod("getViewIdResourceName");
        mGetClass = cNode.getMethod("getClassName");
        mGetPkg = cNode.getMethod("getPackageName");
        mGetBounds = cNode.getMethod("getBoundsInScreen", cRect);
        mGetChildCount = cNode.getMethod("getChildCount");
        mGetChild = cNode.getMethod("getChild", int.class);
        mIsClickable = cNode.getMethod("isClickable");
        mIsCheckable = cNode.getMethod("isCheckable");
        mIsChecked = cNode.getMethod("isChecked");
        mIsEnabled = cNode.getMethod("isEnabled");
        mIsScrollable = cNode.getMethod("isScrollable");
        mIsFocused = cNode.getMethod("isFocused");
        mIsPassword = cNode.getMethod("isPassword");
        try { mIsVisible = cNode.getMethod("isVisibleToUser"); } catch (Throwable ignored) {}
        try { mIsEditable = cNode.getMethod("isEditable"); } catch (Throwable ignored) {}
        try { mRecycle = cNode.getMethod("recycle"); } catch (Throwable ignored) {}
    }

    private static void handleClient(Object client, byte[] expectedToken) {
        try {
            Class<?> cSock = client.getClass();
            BufferedReader in = new BufferedReader(
                new InputStreamReader((java.io.InputStream) cSock.getMethod("getInputStream").invoke(client), StandardCharsets.UTF_8)
            );
            BufferedWriter out = new BufferedWriter(
                new OutputStreamWriter((java.io.OutputStream) cSock.getMethod("getOutputStream").invoke(client), StandardCharsets.UTF_8)
            );
            String line;
            while ((line = in.readLine()) != null) {
                LAST_REQUEST_MS.set(System.currentTimeMillis());
                String resp = dispatch(line, expectedToken);
                out.write(resp);
                out.write('\n');
                out.flush();
            }
        } catch (Throwable ignored) {
        } finally {
            try { client.getClass().getMethod("close").invoke(client); } catch (Throwable ignored) {}
        }
    }

    private static String dispatch(String line, byte[] expectedToken) {
        // Minimal line protocol: "<token>\t<cmd>[\t<arg1>\t<arg2>\t<arg3>]"
        String[] parts = line.split("\t", -1);
        if (parts.length < 2) {
            return "{\"ok\":false,\"error\":\"bad_request\"}";
        }
        byte[] given = parts[0].getBytes(StandardCharsets.UTF_8);
        if (!MessageDigest.isEqual(given, expectedToken)) {
            return "{\"ok\":false,\"error\":\"unauthorized\"}";
        }
        String cmd = parts[1];
        try {
            if ("ping".equals(cmd)) {
                return "{\"ok\":true,\"seq\":" + EVENT_SEQ.get() + "}";
            }
            if ("seq".equals(cmd)) {
                return "{\"ok\":true,\"seq\":" + EVENT_SEQ.get() + ",\"package\":" + jsonStr(getFocusPackage()) + "}";
            }
            if ("focus".equals(cmd)) {
                return "{\"ok\":true,\"package\":" + jsonStr(getFocusPackage()) + ",\"seq\":" + EVENT_SEQ.get() + "}";
            }
            if ("dump".equals(cmd)) {
                return dumpJson();
            }
            if ("wait_change".equals(cmd)) {
                long afterSeq = parts.length > 2 && !parts[2].isEmpty() ? Long.parseLong(parts[2]) : EVENT_SEQ.get();
                long timeoutMs = parts.length > 3 && !parts[3].isEmpty() ? Long.parseLong(parts[3]) : 1500L;
                long settleMs = parts.length > 4 && !parts[4].isEmpty() ? Long.parseLong(parts[4]) : 140L;
                return waitChange(afterSeq, timeoutMs, settleMs);
            }
            if ("wait_node".equals(cmd)) {
                String targetText = parts.length > 2 ? parts[2] : "";
                String targetId = parts.length > 3 ? parts[3] : "";
                long timeoutMs = parts.length > 4 && !parts[4].isEmpty() ? Long.parseLong(parts[4]) : 1500L;
                return waitNode(targetText, targetId, timeoutMs);
            }
            return "{\"ok\":false,\"error\":\"unknown_cmd\"}";
        } catch (Throwable t) {
            return "{\"ok\":false,\"error\":" + jsonStr(t.getClass().getSimpleName() + ":" + t.getMessage()) + "}";
        }
    }

    private static Object getActiveRoot() throws Exception {
        Object root = mGetRoot.invoke(uiAutomation);
        if (root != null) {
            return root;
        }
        if (mGetWindows != null && mWinGetRoot != null) {
            @SuppressWarnings("unchecked")
            List<Object> windows = (List<Object>) mGetWindows.invoke(uiAutomation);
            if (windows != null) {
                Object fallback = null;
                for (Object w : windows) {
                    if (w == null) continue;
                    int type = (Integer) mWinGetType.invoke(w);
                    if (type != 1) continue; // TYPE_APPLICATION
                    Object r = mWinGetRoot.invoke(w);
                    if (r == null) continue;
                    if ((Boolean) mWinIsActive.invoke(w)) {
                        return r;
                    }
                    if (fallback == null) {
                        fallback = r;
                    }
                }
                return fallback;
            }
        }
        return null;
    }

    private static String getFocusPackage() {
        try {
            Object root = getActiveRoot();
            if (root != null) {
                Object pkg = mGetPkg.invoke(root);
                if (pkg != null) {
                    String s = pkg.toString();
                    if (!s.isEmpty()) {
                        return s;
                    }
                }
            }
        } catch (Throwable ignored) {}
        return lastWindowPkg;
    }

    private static String waitChange(long afterSeq, long timeoutMs, long settleMs) throws Exception {
        long deadline = System.currentTimeMillis() + Math.max(50L, Math.min(timeoutMs, 10000L));
        long settle = Math.max(40L, Math.min(settleMs, 2000L));
        boolean changed = false;
        synchronized (EVENT_LOCK) {
            while (true) {
                long now = System.currentTimeMillis();
                if (EVENT_SEQ.get() > afterSeq) {
                    changed = true;
                    long quiet = now - LAST_EVENT_MS.get();
                    if (quiet >= settle) {
                        break;
                    }
                    long wait = Math.min(settle - quiet, deadline - now);
                    if (wait <= 0) break;
                    EVENT_LOCK.wait(wait);
                } else {
                    long rem = deadline - now;
                    if (rem <= 0) break;
                    EVENT_LOCK.wait(Math.min(rem, 100L));
                }
                if (System.currentTimeMillis() >= deadline) {
                    break;
                }
            }
        }
        return dumpJsonWithChanged(changed);
    }

    private static String waitNode(String targetText, String targetId, long timeoutMs) throws Exception {
        long deadline = System.currentTimeMillis() + Math.max(50L, Math.min(timeoutMs, 10000L));
        while (true) {
            long seqBefore = EVENT_SEQ.get();
            String dump = dumpJson();
            if (matchesTarget(dump, targetText, targetId)) {
                return dump;
            }
            long rem = deadline - System.currentTimeMillis();
            if (rem <= 0) {
                return dump;
            }
            synchronized (EVENT_LOCK) {
                if (EVENT_SEQ.get() == seqBefore) {
                    EVENT_LOCK.wait(Math.min(rem, 80L));
                }
            }
        }
    }

    private static boolean matchesTarget(String dump, String targetText, String targetId) {
        if (!targetId.isEmpty() && dump.contains("\"id\":" + jsonStr(targetId))) {
            return true;
        }
        if (!targetText.isEmpty()) {
            String quoted = jsonStr(targetText);
            if (dump.contains("\"text\":" + quoted) || dump.contains("\"desc\":" + quoted)) {
                return true;
            }
        }
        return false;
    }

    private static String dumpJson() throws Exception {
        return dumpJsonWithChanged(true);
    }

    private static String dumpJsonWithChanged(boolean changed) throws Exception {
        Object root = getActiveRoot();
        String pkg = lastWindowPkg;
        StringBuilder sb = new StringBuilder(4096);
        sb.append("{\"ok\":true,\"changed\":").append(changed ? "true" : "false");
        sb.append(",\"seq\":").append(EVENT_SEQ.get());
        if (root != null) {
            Object rp = mGetPkg.invoke(root);
            if (rp != null && !rp.toString().isEmpty()) {
                pkg = rp.toString();
            }
        }
        sb.append(",\"package\":").append(jsonStr(pkg));
        sb.append(",\"nodes\":[");
        if (root != null) {
            int[] state = new int[]{0, 0}; // [count, emitted]
            Object rect = cRect.getConstructor().newInstance();
            collectNode(root, 0, state, rect, sb);
        }
        sb.append("]}");
        return sb.toString();
    }

    private static void collectNode(Object node, int depth, int[] state, Object rect, StringBuilder sb) {
        if (node == null || depth > MAX_DEPTH || state[0] >= MAX_NODES) {
            return;
        }
        state[0]++;
        try {
            boolean visible = true;
            if (mIsVisible != null) {
                visible = (Boolean) mIsVisible.invoke(node);
            }
            mGetBounds.invoke(node, rect);
            int l = fLeft.getInt(rect);
            int t = fTop.getInt(rect);
            int r = fRight.getInt(rect);
            int b = fBottom.getInt(rect);
            if (visible && l < r && t < b) {
                boolean pwd = (Boolean) mIsPassword.invoke(node);
                String text = pwd ? "" : str(mGetText.invoke(node));
                String desc = pwd ? "" : str(mGetDesc.invoke(node));
                String id = str(mGetViewId.invoke(node));
                String cls = str(mGetClass.invoke(node));
                String pkg = str(mGetPkg.invoke(node));
                boolean click = (Boolean) mIsClickable.invoke(node);
                boolean check = (Boolean) mIsCheckable.invoke(node);
                boolean checked = (Boolean) mIsChecked.invoke(node);
                boolean enabled = (Boolean) mIsEnabled.invoke(node);
                boolean scroll = (Boolean) mIsScrollable.invoke(node);
                boolean focused = (Boolean) mIsFocused.invoke(node);
                boolean editable = mIsEditable != null && (Boolean) mIsEditable.invoke(node);

                boolean keep = !text.isEmpty() || !desc.isEmpty() || click || check || pwd || editable || scroll;
                if (keep) {
                    if (state[1] > 0) sb.append(',');
                    state[1]++;
                    sb.append("{\"text\":").append(jsonStr(text));
                    if (!desc.isEmpty()) sb.append(",\"desc\":").append(jsonStr(desc));
                    if (!id.isEmpty()) sb.append(",\"id\":").append(jsonStr(id));
                    if (!cls.isEmpty()) sb.append(",\"cls\":").append(jsonStr(cls));
                    if (!pkg.isEmpty()) sb.append(",\"pkg\":").append(jsonStr(pkg));
                    sb.append(",\"bounds\":[").append(l).append(',').append(t).append(',').append(r).append(',').append(b).append(']');
                    if (click) sb.append(",\"click\":true");
                    if (check) sb.append(",\"check\":true");
                    if (checked) sb.append(",\"checked\":true");
                    if (!enabled) sb.append(",\"enabled\":false");
                    if (scroll) sb.append(",\"scroll\":true");
                    if (focused) sb.append(",\"focused\":true");
                    if (editable) sb.append(",\"editable\":true");
                    if (pwd) sb.append(",\"pwd\":true");
                    sb.append('}');
                }
            }
            int childCount = (Integer) mGetChildCount.invoke(node);
            for (int i = 0; i < childCount && state[0] < MAX_NODES; i++) {
                Object child = mGetChild.invoke(node, i);
                if (child != null) {
                    collectNode(child, depth + 1, state, rect, sb);
                    if (mRecycle != null) {
                        try { mRecycle.invoke(child); } catch (Throwable ignored) {}
                    }
                }
            }
        } catch (Throwable ignored) {
        }
    }

    private static String str(Object o) {
        if (o == null) return "";
        String s = o.toString().trim();
        return s.length() > 240 ? s.substring(0, 240) : s;
    }

    private static String jsonStr(String s) {
        if (s == null || s.isEmpty()) return "\"\"";
        StringBuilder sb = new StringBuilder(s.length() + 2);
        sb.append('"');
        for (int i = 0; i < s.length(); i++) {
            char c = s.charAt(i);
            switch (c) {
                case '"': sb.append("\\\""); break;
                case '\\': sb.append("\\\\"); break;
                case '\b': sb.append("\\b"); break;
                case '\f': sb.append("\\f"); break;
                case '\n': sb.append("\\n"); break;
                case '\r': sb.append("\\r"); break;
                case '\t': sb.append("\\t"); break;
                default:
                    if (c < 0x20) {
                        sb.append(String.format("\\u%04x", (int) c));
                    } else {
                        sb.append(c);
                    }
            }
        }
        sb.append('"');
        return sb.toString();
    }
}
