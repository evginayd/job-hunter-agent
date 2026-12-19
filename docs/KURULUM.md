# Kurulum rehberi

Bu adımları bir kez yapman yeterli. Her adımdan sonra `python -m jobhunter run` ile deneyebilirsin. Eksik parçalar atlanır, çalıştırma bozulmaz.

Komutlar proje klasöründe (`C:\Users\Evgin\repos\job_hunter_agent`) çalıştırılır. `python` yerine `.venv\Scripts\python` kullan.

## 1. Claude API anahtarı (zorunlu, puanlama için)

1. [console.anthropic.com](https://console.anthropic.com) adresinde oturum aç. Bu, claude.ai aboneliğinden ayrı bir hesap ve faturadır.
2. **Billing** bölümünden 5 dolar kadar kredi yükle.
3. **API Keys → Create Key** ile anahtarı oluştur ve kopyala.
4. `.env.example` dosyasını `.env` adıyla kopyala, sonra `ANTHROPIC_API_KEY=` satırına anahtarı yapıştır.

**Maliyet:** Puanlama Claude Haiku ile yapılır ve ilan başına yaklaşık $0.0003 tutar. Günde 60 ilan puanlansa bile ayda 1 doların altında kalır. `python -m jobhunter stats` her zaman gerçek harcamayı gösterir.

## 2. Telegram botu (günlük özet için)

1. Telegram'da **@BotFather**'a `/newbot` yaz. Bota bir isim ve `_bot` ile biten bir kullanıcı adı ver.
2. Verdiği token'ı `.env` dosyasındaki `TELEGRAM_BOT_TOKEN=` satırına yaz.
3. Telegram'da kendi botunu aç ve ona herhangi bir mesaj gönder (örneğin "merhaba").
4. Şu komutu çalıştır:
   ```powershell
   .venv\Scripts\python -m jobhunter telegram-setup
   ```
   Komutun yazdığı `TELEGRAM_CHAT_ID=...` satırını `.env` dosyasına ekle.

Bot sadece senin sohbetinden gelen buton basışlarını kabul eder.

## 3. Gmail bağlantısı (iş alarmı mailleri için)

Erişim **salt okunur** (`gmail.readonly`). Ajan mail gönderemez, silemez, değiştiremez.

1. [console.cloud.google.com](https://console.cloud.google.com) adresinde yeni bir proje oluştur (adı örneğin `jobhunter`).
2. **APIs & Services → Library** bölümünde **Gmail API**'yi bul ve **Enable** de.
3. **OAuth consent screen** (Google Auth Platform) ayarlarını yap:
   - User type: **External**
   - Uygulama adı: `jobhunter`. Destek maili olarak kendi mailini yaz.
   - **Test users** listesine kendi Gmail adresini ekle.
4. **Credentials → Create credentials → OAuth client ID** yolunu izle. Application type olarak **Desktop app** seç.
5. İnen JSON dosyasını `data\secrets\gmail_credentials.json` adıyla kaydet.
6. Şu komutu çalıştır:
   ```powershell
   .venv\Scripts\python -m jobhunter gmail-auth
   ```
   Tarayıcı açılır, Gmail hesabını seç. "Google bu uygulamayı doğrulamadı" uyarısı çıkarsa normaldir, çünkü uygulama senin kendi uygulaman. **Advanced → Go to jobhunter** yolundan devam et.

> **Önemli:** Uygulama "Testing" durumundayken Google, oturum izinlerini **7 günde bir** sıfırlar. Her hafta yeniden `gmail-auth` çalıştırmak istemiyorsan, OAuth consent screen sayfasında **Publish app** ile durumu "In production" yap. Doğrulama gerekmez, sadece yukarıdaki uyarıyı görürsün.

## 4. İş alarmlarını kur

Ajan bu sitelerden gelen alarm maillerini okur. Ne kadar çok alarm kurarsan o kadar çok ilan bulur.

| Site | Ne yapmalı |
|---|---|
| **LinkedIn** | Jobs bölümünde "software engineer" ara, konum İstanbul, Experience level "Entry level" ve "Associate" seç, sonra **Set alert** de (günlük, e-posta). Aynısını "yazılım geliştirici", "backend developer", "AI engineer", "React Native" için de yap. |
| **Kariyer.net** | Arama yapıp **İş alarmı oluştur** de. Pozisyon seviyesi: Yeni başlayan / Uzman yardımcısı. |
| **Indeed** | Arama yap, sonra "Bu arama için iş ilanı e-postaları al" seçeneğini aç. |
| **Youthall**, **Coderspace**, **Techcareer** | Profil oluştur ve e-posta bildirimlerini aç. Yeni mezun programları için çok değerli. |

Yeni bir site eklersen gönderen alan adını `config\settings.yaml` dosyasındaki `gmail.query` satırına ekle.

## 5. Profilini kontrol et

`data\profile.yaml` dosyası CV'lerinden (`Documents\cv-source`) oluşturuldu. Ajan senin hakkında sadece bu dosyadaki bilgileri kullanır. Yeni bir proje veya sertifika eklediğinde bu dosyayı güncelle:

- Her maddenin İngilizce (`en`) ve Türkçe (`tr`) hali ve benzersiz bir `id`'si var. Uyarlanmış CV'deki her madde bu id'lerden birine dayanmak zorunda.
- Link için `[metin](https://...)`, kalın yazı için `**metin**` kullanabilirsin.
- CV fotoğrafı `data\photo.png`.

## 5b. 👍 sonrası: uyarlanmış CV ve ön yazı

Özetteki bir ilana 👍 bastığında ajan:

1. İlanın sadece başlığı varsa (LinkedIn maillerinden gelenler) ilan metnini ister. Metni ilan sayfasından kopyalayıp o mesajı **yanıtlayarak** yapıştır, ya da "Başlığa göre hazırla"ya bas.
2. İlana göre tek sayfalık CV'ni (senin tasarımınla, ilanın dilinde) ve bir ön yazı hazırlar, uydurma bilgi olup olmadığını kontrol eder.
3. PDF'i, ön yazıyı ve kontrol uyarılarını Telegram'a gönderir. Başvuruyu sen yaparsın, sonra **✅ Başvurdum**'a basarsın.

İlan başına birkaç sent tutar; günde en fazla 8 tane hazırlanır (`config\settings.yaml` → `tailoring.max_per_day`). Dosyalar `data\applications\` altında durur.

Butonlara bastığında hemen yanıt alman için bot açık olmalı:

```powershell
.venv\Scripts\python -m jobhunter bot
```

Bot açık değilse basışların bir sonraki `run` çalıştırmasında işlenir (Telegram 24 saat saklar).

## 5c. Başvuru sonrası: şirket cevaplarının takibi

Ajan aynı Gmail bağlantısıyla (sadece okuma) gelen kutundaki şirket cevaplarını izler: başvuru alındı, başvurun görüntülendi, test/ödev, mülakat daveti, teklif, olumsuz dönüş, belge isteği, işe alımcı mesajı.

- Sadece işe alımla ilgili görünen mailler (başvurduğun şirketlerin adı, "başvuru", "mülakat", "interview" gibi kelimeler) Claude'a gönderilir. Diğer maillerin hiçbir yere gitmez.
- Mail doğru başvuruyla eşleştirilir ve başvurunun durumu güncellenir. Durum sadece ileri gider: başvuruldu → test → mülakat → teklif ya da olumsuz.
- LinkedIn Easy Apply gibi bu aracın dışında yaptığın başvurular, onay mailinden otomatik olarak listeye eklenir.
- Test, mülakat ve teklif mailleri Telegram'a tek tek gelir: ne yapman gerektiği, son tarih ve "📧 Maili aç" butonu ile. "Başvurun alındı" gibi mailler tek bir mesajda toplanır.
- Telegram'da **/basvurular** yaz: tüm başvuruların aşamalarına göre listelenir; 14 gündür cevap gelmeyenler işaretlenir.
- Ajan asla senin adına mail göndermez.

Günlük `run` cevapları bir kez kontrol eder. `bot` açıksa 30 dakikada bir kontrol eder (`config\settings.yaml` → `tracking.check_every_minutes`). Elle kontrol etmek için:

```powershell
.venv\Scripts\python -m jobhunter track --send
```

## 6. Şirket ekle

Bir şirketin kariyer sayfası `jobs.lever.co/xyz`, `boards.greenhouse.io/xyz`, `jobs.ashbyhq.com/xyz` gibi bir adresteyse şu komutu çalıştır:

```powershell
.venv\Scripts\python -m jobhunter probe xyz
```

Sonuç çıkarsa şirketi `config\companies.yaml` dosyasına ekle.

## 7. Her gün otomatik çalıştır (Windows)

Görev, 11:00'den itibaren 12 saat boyunca her saat başı ve oturum açtıktan 3 dakika sonra `run --daily` komutunu çalıştırır, pencere açmaz:

- **Tam çalışma günde bir kez yapılır:** saat 11:00'i geçtikten sonra bilgisayarın ilk açık olduğu anda. Bilgisayarı 13:00'te açarsan özet 13:03 civarında gelir.
- **Diğer saatlerde ajan sadece Telegram'ı kontrol eder.** Bastığın 👍'nın CV'si en geç bir saat içinde gelir.
- Saati değiştirmek için `config\settings.yaml` → `schedule.daily_at`.

Görevi oluşturmak için PowerShell'de (yönetici gerekmez):

```powershell
$action = New-ScheduledTaskAction -Execute "C:\Users\Evgin\repos\job_hunter_agent\.venv\Scripts\pythonw.exe" -Argument "-m jobhunter run --daily" -WorkingDirectory "C:\Users\Evgin\repos\job_hunter_agent"
$hourly = New-ScheduledTaskTrigger -Daily -At "11:00"
$hourly.Repetition = (New-ScheduledTaskTrigger -Once -At "11:00" -RepetitionInterval (New-TimeSpan -Hours 1) -RepetitionDuration (New-TimeSpan -Hours 12)).Repetition
$logon = New-ScheduledTaskTrigger -AtLogOn -User "$env:USERDOMAIN\$env:USERNAME"
$logon.Delay = "PT3M"
$settings = New-ScheduledTaskSettingsSet -StartWhenAvailable -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -RunOnlyIfNetworkAvailable -ExecutionTimeLimit (New-TimeSpan -Hours 1) -MultipleInstances IgnoreNew
Register-ScheduledTask -TaskName "jobhunter" -Action $action -Trigger @($hourly, $logon) -Settings $settings -Force
```

- Görev sadece oturumun açıkken çalışır.
- Loglar `data\jobhunter.log` dosyasına yazılır.
- Hemen denemek için: `Start-ScheduledTask -TaskName "jobhunter"`
- Görevi silmek için: `Unregister-ScheduledTask -TaskName "jobhunter" -Confirm:$false`

Butonlara anında cevap istersen bir terminalde `.venv\Scripts\python -m jobhunter bot` komutunu açık bırak.
