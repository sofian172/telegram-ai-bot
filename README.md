# بوت تيليجرام للذكاء الاصطناعي (وكيل)

بوت محادثة على تيليجرام يرد على كل رسالة باستخدام نموذج مجاني من OpenRouter (معرفاته تنتهي بـ `:free`)، مع **أدوات** (توليد صور، تشغيل كود، حسابات، جلب صفحات، بحث، وقت) و**واجهة أزرار ملونة**.

يعمل البوت داخل **GitHub Actions** بدون أي سيرفر عام، ويستخدم **long polling** (`getUpdates`) لاستقبال الرسائل. لا يحتاج إلى Vercel ولا إلى أي استضافة أخرى.

## المزايا

- يرد على كل رسالة نصية عبر نموذج مجاني من OpenRouter، مع قائمة نماذج بديلة.
- ذاكرة قصيرة لكل محادثة (آخر 10 رسائل).
- **أزرار inline ملونة**: أزرق (أساسي)، أخضر (نجاح)، أحمر (خطر/إيقاف).
- **مؤشر تفكير** (⠋⠙⠹...) مع خطوات وزر ⏹️ إيقاف.
- **مؤشر كتابة** (typing) أثناء المعالجة.
- **أدوات** للنموذج: توليد صورة (Pollinations)، تشغيل كود (OnlineCompiler guest)، حساب، جلب URL، بحث (DuckDuckGo)، وقت.
- الأوامر: `/start` `/menu` `/help` `/reset` `/cancel` `/image` `/code` `/search`.
- عند حدوث أي خطأ يرسل رسالة عربية قصيرة ولطيفة.

## المتطلبات

- حساب GitHub.
- مفتاح OpenRouter API: https://openrouter.ai/keys
- توكن بوت تيليجرام: @BotFather

## الإعداد على GitHub

### 1. إنشاء المستودع ورفع الملفات

ارفع ملفات المشروع إلى مستودع (مثلاً `telegram-ai-bot`). اجعله **عاماً (Public)** لتجنب استهلاك دقائق Actions.

### 2. إضافة الأسرار (Secrets)

Settings → Secrets and variables → Actions → New repository secret

| الاسم | القيمة |
| --- | --- |
| `OPENROUTER_API_KEY` | مفتاح OpenRouter |
| `TELEGRAM_BOT_TOKEN` | توكن البوت |

### 3. تشغيل البوت

- تلقائياً كل 6 ساعات (Cron: `0 */6 * * *`).
- فوراً: Actions → Telegram AI Bot → Run workflow.

## تجربة البوت

1. افتح تيليجرام وابحث عن البوت.
2. أرسل `/start` أو اضغط Start.
3. أرسل أي رسالة؛ ستظهر أزرار ملونة.
4. `/image وصف` توليد صورة، `/code لغة` + كود، `/search استعلام`.
5. `/reset` مسح، `/cancel` إيقاف.

## التشغيل المحلي

```bash
python -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env
export OPENROUTER_API_KEY="..."
export TELEGRAM_BOT_TOKEN="..."
python bot.py
```

## ملاحظات

- النماذج المجانية على OpenRouter لها حدود. عند تجاوز الحد يجرّب البوت النموذج التالي.
- الذاكرة in-memory فقط: تُمسح عند إعادة التشغيل.
- تشغيل الكود (guest) محدود بـ 20 تشغيل/ساعة لكل عنوان.
- لا تشارك المفاتيح. إذا تسرّبا، أعِد توليدهما.
- الأزرار الملونة تتطلب Telegram 9.4+ (العملاء الأقدم يعرضونها بدون لون).
