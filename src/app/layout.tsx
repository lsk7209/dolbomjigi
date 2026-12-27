import type { Metadata } from 'next';
import { Geist, Geist_Mono } from 'next/font/google';
import SiteScripts from '@/components/analytics/SiteScripts';
import { Analytics } from '@vercel/analytics/next';
import { SpeedInsights } from '@vercel/speed-insights/next';
import ActionEvents from '@/components/common/ActionEvents';
import Header from '@/components/layout/Header';
import Footer from '@/components/layout/Footer';
import { SITE_URL, SITE_NAME } from '@/lib/config';
import './globals.css';

// ─────────────────────────────────────────
// 폰트
// ─────────────────────────────────────────

const geistSans = Geist({
  variable: '--font-geist-sans',
  subsets: ['latin'],
});

const geistMono = Geist_Mono({
  variable: '--font-geist-mono',
  subsets: ['latin'],
});

// ─────────────────────────────────────────
// 사이트 전체 메타태그 기본값
// ─────────────────────────────────────────

const DEFAULT_TITLE = `${SITE_NAME} - 돌봄로봇 종합 정보 포털`;
const DEFAULT_DESCRIPTION =
  '노인·장애인 돌봄로봇, 재활로봇, 지원사업 정보를 한눈에. 효돌, 다솜, 보미 등 국내 돌봄로봇 비교 가이드와 전국 지원사업 안내.';

export const metadata: Metadata = {
  metadataBase: new URL(SITE_URL),
  title: {
    default: DEFAULT_TITLE,
    template: `%s | ${SITE_NAME}`,
  },
  description: DEFAULT_DESCRIPTION,
  keywords: [
    '돌봄로봇',
    '반려로봇',
    '효돌',
    '다솜',
    '노인 돌봄',
    '재활로봇',
    '시니어 로봇',
    'AI 돌봄',
    '돌봄로봇 지원사업',
    '독거노인 로봇',
  ],
  authors: [{ name: SITE_NAME, url: SITE_URL }],
  creator: SITE_NAME,
  publisher: SITE_NAME,
  robots: {
    index: true,
    follow: true,
    googleBot: {
      index: true,
      follow: true,
      'max-video-preview': -1,
      'max-image-preview': 'large',
      'max-snippet': -1,
    },
  },
  openGraph: {
    type: 'website',
    locale: 'ko_KR',
    url: SITE_URL,
    siteName: SITE_NAME,
    title: DEFAULT_TITLE,
    description: DEFAULT_DESCRIPTION,
    images: [
      {
        url: `${SITE_URL}/og-image.png`,
        width: 1200,
        height: 630,
        alt: `${SITE_NAME} - 돌봄로봇 종합 정보`,
      },
    ],
  },
  twitter: {
    card: 'summary_large_image',
    title: DEFAULT_TITLE,
    description: DEFAULT_DESCRIPTION,
    images: [`${SITE_URL}/og-image.png`],
  },
  alternates: {
    types: {
      'application/rss+xml': `${SITE_URL}/feed.xml`,
    },
  },
  verification: {
    google: process.env.NEXT_PUBLIC_GOOGLE_SITE_VERIFICATION,
    other: {
      'naver-site-verification':
        process.env.NEXT_PUBLIC_NAVER_SITE_VERIFICATION ??
        '21c59e7fce80610cc93453b3ad89ab4ef52d588e',
    },
  },
};

// ─────────────────────────────────────────
// 루트 레이아웃
// ─────────────────────────────────────────

const GA_ID = process.env.NEXT_PUBLIC_GA_ID ?? 'G-09901YJY2H';
const ADSENSE_PUBLISHER_ID =
  process.env.NEXT_PUBLIC_ADSENSE_PUBLISHER_ID ?? 'ca-pub-3050601904412736';

const websiteJsonLd = {
  '@context': 'https://schema.org',
  '@type': 'WebSite',
  name: SITE_NAME,
  url: SITE_URL,
  inLanguage: 'ko-KR',
  publisher: {
    '@type': 'Organization',
    name: SITE_NAME,
    url: SITE_URL,
  },
};

const organizationJsonLd = {
  '@context': 'https://schema.org',
  '@type': 'Organization',
  name: SITE_NAME,
  url: SITE_URL,
};

export default function RootLayout({
  children,
}: Readonly<{
  children: React.ReactNode;
}>) {
  const liveTelemetry = process.env.NEXT_PUBLIC_LOCAL_PREVIEW !== '1';
  const vercelTelemetry = liveTelemetry && process.env.VERCEL === '1';
  return (
    <html
      lang="ko"
      className={`${geistSans.variable} ${geistMono.variable} h-full antialiased`}
    >
      <head>
        <script
          type="application/ld+json"
          dangerouslySetInnerHTML={{
            __html: JSON.stringify(websiteJsonLd).replace(/</g, '\\u003c'),
          }}
        />
        <script
          type="application/ld+json"
          dangerouslySetInnerHTML={{
            __html: JSON.stringify(organizationJsonLd).replace(/</g, '\\u003c'),
          }}
        />
        {/* RSS 피드 자동 감지 */}
        <link
          rel="alternate"
          type="application/rss+xml"
          title={`${SITE_NAME} RSS 피드`}
          href="/feed.xml"
        />
        {/* 파비콘 */}
        <link rel="icon" href="/favicon.ico" sizes="any" />
        <link rel="apple-touch-icon" href="/apple-touch-icon.png" />
      </head>
      <body className="min-h-full flex flex-col bg-white text-gray-900">
        {/* 헤더 */}
        <Header />

        {/* 메인 콘텐츠 */}
        <div className="flex-1">{children}</div>

        {/* 푸터 */}
        <Footer />

        {/* Vercel Analytics & Speed Insights */}
        {vercelTelemetry && <><Analytics /><SpeedInsights /></>}
        {liveTelemetry && <ActionEvents />}

        {liveTelemetry && <SiteScripts adsensePublisherId={ADSENSE_PUBLISHER_ID} gaId={GA_ID} />}
      </body>
    </html>
  );
}
