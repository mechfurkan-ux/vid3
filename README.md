# Video Studio — Kirp & Birlestir

Clipchamp benzeri: videolari onizle, oynatirken **S** tusuyla kes,
istemedigin parcayi tikla, "Birlestir" de otomatik olarak bosluklari
atlayip geri kalanini kayipsiz birlestirsin.

## Onceki .exe'yi guncelleme (5 dakika, tek seferlik)

1. GitHub'daki reponu ac (ornegin `mechfurkan-ux/vids`).
2. Eski `video_merger.py` dosyasini sil: dosyaya tikla > sag ustte cop
   kutusu/uc nokta menusu > "Delete file" > commit.
3. "Add file" > "Upload files" ile bu klasordeki `app.py` ve
   `requirements.txt` dosyalarini yukle, commit et.
4. `.github/workflows/build.yml` dosyasini ac, kalem (duzenle) ikonuna
   tikla, icerigini tamamen sil, bu klasordeki `build.yml` icerigiyle
   degistir, commit et.
5. "Actions" sekmesine git, "Windows EXE Derle" > "Run workflow".
6. ~2-3 dakika sonra "Artifacts" bolumunden `VideoStudio-windows` zip'ini
   indir, ac, icindeki `VideoStudio.exe`'yi kullan (eski
   `VideoBirlestirici.exe`'nin yerine bunu kullanacaksin).

## Kullanim

1. `VideoStudio.exe`'yi cift tikla. Birkac saniye icinde tarayicinda
   (Edge/Chrome) otomatik olarak bir sayfa acilir — arayuz burasi.
   (Arka planda kucuk, bos bir pencere de acilabilir; bu normal, kapatma —
   dosya secme pencerelerini o yonetiyor. Kapatirsan program da kapanir.)
2. Sol ustten **surukle-birak alanina videolarini surukle** (Windows
   Dosya Gezgini'nden dogrudan), ya da **"+ Video Ekle"** butonuyla klasik
   dosya secme penceresini kullan.
   - Not: Surukle-birak, tarayici guvenligi geregi dosyanin bir kopyasini
     gecici bir klasore alir (kopyalama suresi dosya buyuklugune gore
     birkac saniye surebilir); "+ Video Ekle" ise dosyayi oldugu yerden
     dogrudan kullanir, kopyalama yapmaz.
3. Listeden bir videoya tikla, sagda oynatici ve altinda zaman cizelgesi
   acilsin.
4. Videoyu oynat, istedigin ani (kesmek istedigin nokta) yakalayinca
   klavyeden **S** tusuna bas — o noktada klip ikiye bolunur.
5. Istemedigin parcaya (zaman cizelgesindeki bloklara) tikla —
   kirmizi/uzeri cizili hale gelir, yani birlestirmede atlanir. Tekrar
   tiklarsan geri gelir.
6. Istersen "Isme Gore Sirala" / "Tarihe Gore Sirala" ile videolarin
   sirasini, listede oklarla da elle sirasini degistirebilirsin.
7. "Uyumlulugu Kontrol Et" ile videolarin birlesip birlesmeyecegini
   onceden gorebilirsin.
8. **"Birlestir..."** butonuna bas, cikti dosyasinin adini/konumunu sec.
   Program:
   - Hic kesilmemis videolari aynen (kayipsiz, `-c copy`) kullanir.
   - Kestigin videolarda, tuttugun parcalari TAM istedigin noktada
     kesebilmek icin (video sikistirma yapisi geregi) kisa bir sure
     yeniden encode eder (kalite kaybi gozle fark edilmeyecek duzeyde
     kucuktur).
   - Sonunda tum parcalari kayipsiz (`-c copy`) birlestirir.


## Kesme ve ses kapatma (yeni)

- Kesmek icin iki yol var: oynatirken **S** tusu, ya da zaman cizelgesinin
  altindaki kutuya saniye yazip (ornek: `45` veya `1:30`) **"Bu saniyede kes"**.
- Kesince video "Bolum 1, Bolum 2..." diye listelenir. Her bolumde:
  **Sil / Geri al**, **Sesi kapat / Sesi ac**, **Sadece bunu tut**, **Oynat**.
- Ornek: 2 dakikalik videoyu 45. saniyeden kes, Bolum 1'in sesini kapat,
  istersen Bolum 2'yi sil ya da "Sadece bunu tut" de, sonra Birlestir.
- Sesi kapatilan bolumde goruntu aynen kalir, ses yerine sessizlik yazilir
  (oynaticida da o bolumde ses kisilir). Sesi kapatilan bolumler de kare-hassas
  kesim gibi kisa sureligine yeniden encode edilir.


## Klavye kisayollari

| Tus | Ne yapar |
|---|---|
| Bosluk | Oynat / durdur |
| S | Bulundugun yerden kes |
| Sol / Sag ok | 1 sn geri / ileri (Shift ile 5 sn) |
| , ve . | Tek kare geri / ileri |
| Del | Bulundugun bolumu sil / geri al |
| M | Bulundugun bolumun sesini kapat / ac |
| Home / End | Basa / sona git |

Zaman cizelgesine tiklayarak ya da surukleyerek istedigin ana gidebilirsin.
"Silinenleri atla" acikken onizleme, sildigin bolumleri atlayarak sonucun
nasil olacagini gosterir. Tarayicinin oynatamadigi videolar (ornegin HEVC/MKV)
icin program otomatik hafif bir onizleme kopyasi uretir; birlestirme yine
orijinal dosyadan yapilir.

## Notlar / sinirlamalar

- "S" ile kesim yaptigin videolarin o parcalari kisa sureligine yeniden
  encode edilir (frame-hassas kesim icin sart); hic dokunmadigin videolar
  tamamen kayipsiz kalir.
- Zaman cizelgesindeki bloklara tikladikca "tut/at" durumu degisir;
  silmeden once emin olmak istersen once oynaticidan izleyebilirsin.
- Birlestirilecek videolarin codec/cozunurluk/fps uyumu onemlidir — farkli
  ozelliklere sahip videolari birlestirmeden once "Uyumlulugu Kontrol Et"
  ile bakmani oneririm.
- Ilk acilista Windows SmartScreen uyarisi cikabilir (imzasiz .exe oldugu
  icin normaldir) — "Daha fazla bilgi" > "Yine de calistir".
