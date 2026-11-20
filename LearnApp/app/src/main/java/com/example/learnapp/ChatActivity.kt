package com.example.learnapp

import android.content.Intent
import android.view.GestureDetector
import android.view.MotionEvent
import android.view.View
import android.widget.ImageView
import android.widget.PopupMenu
import android.widget.TextView
import androidx.appcompat.app.AppCompatActivity
import android.os.Bundle
import androidx.recyclerview.widget.LinearLayoutManager
import androidx.recyclerview.widget.RecyclerView
import java.util.ArrayDeque

class ChatActivity : AppCompatActivity() {

    private lateinit var session: Session
    private lateinit var rv: RecyclerView
    private lateinit var adapter: MsgAdapter
    private val msgs = mutableListOf<Msg>()

    private var currentQid: String? = null
    private val queue = ArrayDeque<String>()
    private var currentMember = MEMBERS.first()     // 当前发题成员（昵称 + 头像）
    private var answerMsgPos = -1                   // 当前"答案"气泡在 msgs 里的位置（双击进入下一题）

    // 消息类型
    data class Msg(
        val kind: Int,           // 0 bot题 1 bot答案 2 用户 3 系统 4 中间提示 5 bot聊天
        val text: String? = null,
        val html: String? = null,
        val qid: String? = null,
        val botAvatar: Int = R.drawable.avatar_1,
        val name: String = "太上老君"
    )

    private companion object {
        const val KIND_BOT_Q = 0
        const val KIND_BOT_A = 1
        const val KIND_SYS = 3
        const val KIND_CENTER = 4
        const val KIND_BOT_TEXT = 5

        // 群成员（昵称 + 头像）
        val MEMBERS = listOf(
            "太上老君" to R.drawable.avatar_1,
            "齐天大圣" to R.drawable.avatar_2,
            "东海龙王" to R.drawable.avatar_3,
            "托塔天王" to R.drawable.avatar_4,
            "二郎真君" to R.drawable.avatar_5,
            "南极仙翁" to R.drawable.avatar_6,
            "镇元大仙" to R.drawable.avatar_7,
            "赤脚大仙" to R.drawable.avatar_8,
            "太白金星" to R.drawable.avatar_9
        )
    }

    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        setContentView(R.layout.activity_chat)
        val key = intent.getStringExtra("key") ?: run { finish(); return }

        session = SessionManager.listSessions(this).firstOrNull { it.key == key }
            ?: run { finish(); return }

        rv = findViewById(R.id.rvChat)
        adapter = MsgAdapter()
        rv.layoutManager = LinearLayoutManager(this)   // 默认居顶向下布局
        rv.adapter = adapter

        findViewById<TextView>(R.id.tvTitle).text = getString(R.string.chat_title)
        findViewById<TextView>(R.id.btnBack).setOnClickListener { finish() }
        findViewById<TextView>(R.id.btnMore).setOnClickListener { anchor ->
            PopupMenu(this, anchor).apply {
                menu.add("搞定（进入归档）")
                menu.add("后续（排到尾部）")
                setOnMenuItemClickListener { item ->
                    when (item.title.toString()) {
                        in "搞定（进入归档）" -> markDone()
                        in "后续（排到尾部）" -> markLater()
                    }
                    true
                }
                show()
            }
        }

        // 初始化队列：未归档 & 未删除 & 未后续（后续的排后面）
        val startQid = intent.getStringExtra("startQid")
        val ordered = session.questions.filter { q ->
            val s = session.statusOf(q.id)
            !s.archived && !s.removed
        }.partition { !session.statusOf(it.id).skipped }
            .let { it.first + it.second }     // 未后续在前，后续在后
        queue.clear()
        // 如果指定了 startQid，把它挪到队头
        val ids = ordered.map { it.id }.toMutableList()
        val startIdx = ids.indexOf(startQid)
        if (startIdx > 0) {
            val id = ids.removeAt(startIdx)
            ids.add(0, id)
        }
        queue.addAll(ids)

        currentMember = randomMember()
        nextQuestion()
    }

    private fun markDone() {
        val id = currentQid ?: return
        session.statusOf(id).archived = true
        session.saveProgress()
        msgs.add(Msg(KIND_SYS, text = "✅ 已归档"))
        adapter.notifyItemInserted(msgs.size - 1); scrollEnd()
        nextQuestion()
    }

    private fun markLater() {
        val id = currentQid ?: return
        session.statusOf(id).skipped = true
        session.saveProgress()
        msgs.add(Msg(KIND_SYS, text = "⏳ 排到尾部"))
        adapter.notifyItemInserted(msgs.size - 1); scrollEnd()
        queue.addLast(id)
        nextQuestion()
    }

    private fun nextQuestion() {
        if (queue.isEmpty()) {
            // 全部过完，再来一轮（已经 archived 的不再进队）
            session.questions.forEach { q ->
                val s = session.statusOf(q.id)
                if (!s.archived && !s.removed) {
                    queue.addLast(q.id)
                }
            }
            if (queue.isEmpty()) {
                msgs.add(Msg(KIND_SYS, text = "🎉 全部题目已搞定！"))
                adapter.notifyItemInserted(msgs.size - 1); scrollEnd()
                currentQid = null
                return
            }
        }
        val id = queue.pollFirst() ?: return
        currentQid = id
        val q = session.questions.firstOrNull { it.id == id } ?: return
        currentMember = randomMember()
        val idx = session.questions.indexOf(q) + 1
        val status = session.statusOf(id)
        val tag = if (status.errorCount > 0) "（候选 · 已错${status.errorCount}次）" else ""
        val html = buildString {
            append("<b>【${idx}/${session.questions.size}】${q.section} 第${q.number}题</b>$tag")
            append(q.stemHtml)
            q.optionsHtml.forEach { append("<br>$it") }
        }
        msgs.add(Msg(KIND_BOT_Q, html = html, qid = id, botAvatar = currentMember.second, name = currentMember.first))
        adapter.notifyItemInserted(msgs.size - 1)
        // 新题目顶部对齐，便于从上往下阅读
        rv.post { rv.scrollToPosition(msgs.size - 1) }
    }

    private fun showAnswer() {
        val id = currentQid ?: return
        val q = session.questions.firstOrNull { it.id == id } ?: return
        // 图片模式题库 explanation_html 为空，不再输出空【解析】标题
        val html = buildString {
            append("<b>【答案】</b>").append(q.answerHtml)
            if (q.explanationHtml.isNotBlank()) append("<br><b>【解析】</b>").append(q.explanationHtml)
        }
        msgs.add(Msg(KIND_BOT_A, html = html, botAvatar = currentMember.second, name = currentMember.first))
        answerMsgPos = msgs.size - 1
        adapter.notifyItemInserted(msgs.size - 1); scrollEnd()
    }

    private fun simulateAgree() {
        val (name, avatar) = MEMBERS.random()
        msgs.add(Msg(KIND_BOT_TEXT, text = "同意", botAvatar = avatar, name = name))
        adapter.notifyItemInserted(msgs.size - 1); scrollEnd()
    }

    private fun scrollEnd() = rv.post { rv.smoothScrollToPosition(msgs.size - 1) }

    /**
     * 气泡双击手势：双击触发 action，仅当 isActive()（气泡仍属于当前题目/答案）时生效，
     * 避免气泡复用后旧监听器误触。
     */
    private inner class DoubleTapGesture(
        private val isActive: () -> Boolean,
        private val action: () -> Unit
    ) : View.OnTouchListener {
        private val detector = GestureDetector(this@ChatActivity,
            object : GestureDetector.SimpleOnGestureListener() {
                override fun onDoubleTap(e: MotionEvent): Boolean {
                    if (isActive()) action()
                    return true
                }
            })

        override fun onTouch(v: View, ev: MotionEvent): Boolean {
            detector.onTouchEvent(ev)
            return true
        }
    }

    private fun randomMember(): Pair<String, Int> = MEMBERS.random()

    inner class MsgAdapter : RecyclerView.Adapter<RecyclerView.ViewHolder>() {
        private val TYPE_BOT = 0
        private val TYPE_USER = 1
        private val TYPE_CENTER = 2

        override fun getItemViewType(pos: Int): Int {
            val m = msgs[pos]
            return when (m.kind) {
                KIND_BOT_Q, KIND_BOT_A, KIND_BOT_TEXT -> TYPE_BOT
                KIND_SYS, KIND_CENTER -> TYPE_CENTER
                else -> TYPE_USER
            }
        }

        override fun onCreateViewHolder(p: android.view.ViewGroup, t: Int): RecyclerView.ViewHolder {
            return when (t) {
                TYPE_BOT -> {
                    val v = layoutInflater.inflate(R.layout.item_bubble_left, p, false)
                    BotVH(v)
                }
                TYPE_USER -> {
                    val v = layoutInflater.inflate(R.layout.item_bubble_right, p, false)
                    UserVH(v)
                }
                else -> {
                    val v = layoutInflater.inflate(R.layout.item_center, p, false)
                    CenterVH(v)
                }
            }
        }

        override fun getItemCount() = msgs.size

        override fun onBindViewHolder(h: RecyclerView.ViewHolder, pos: Int) {
            val m = msgs[pos]
            when (h) {
                is BotVH -> {
                    h.avatar.setImageResource(m.botAvatar)
                    h.name.text = m.name
                    // 聊天消息用正常字号（12sp，大于昵称 11sp），题目/答案保持小字号 8sp
                    val sizeRes = if (m.kind == KIND_BOT_TEXT) R.dimen.chat_text else R.dimen.chat_content_text
                    h.tv.setTextSize(android.util.TypedValue.COMPLEX_UNIT_PX, resources.getDimension(sizeRes))
                    if (m.html != null) HtmlRender.render(this@ChatActivity, m.html, session.dir, h.tv)
                    else h.tv.text = m.text
                    // 双击题目 → 出答案；双击答案 → 归档并进入下一题
                    val g = when {
                        m.kind == KIND_BOT_Q && m.qid == currentQid ->
                            DoubleTapGesture({ m.qid == currentQid }) { showAnswer() }
                        m.kind == KIND_BOT_A && pos == answerMsgPos ->
                            DoubleTapGesture({ msgs.getOrNull(answerMsgPos) === m }) { markDone() }
                        else -> null
                    }
                    // 同时挂在 tv（正文）和 root（气泡 padding 区）
                    h.tv.setOnTouchListener(g)
                    h.root.setOnTouchListener(g)
                    h.avatar.setOnTouchListener(DoubleTapGesture({ true }) { simulateAgree() })
                }
                is UserVH -> {
                    h.avatar.setImageResource(R.drawable.my_avatar)
                    h.tv.text = m.text
                    h.avatar.setOnTouchListener(DoubleTapGesture({ true }) { simulateAgree() })
                }
                is CenterVH -> {
                    h.tv.text = m.text
                }
            }
        }

        inner class BotVH(v: View) : RecyclerView.ViewHolder(v) {
            val root = v
            val avatar: ImageView = v.findViewById(R.id.ivAvatar)
            val name: TextView = v.findViewById(R.id.nameLabel)
            val tv: TextView = v.findViewById(R.id.tvBubble)
        }
        inner class UserVH(v: View) : RecyclerView.ViewHolder(v) {
            val avatar: ImageView = v.findViewById(R.id.ivAvatar)
            val tv: TextView = v.findViewById(R.id.tvBubble)
        }
        inner class CenterVH(v: View) : RecyclerView.ViewHolder(v) {
            val tv: TextView = v.findViewById(R.id.tvCenter)
        }
    }
}
